"""Validated inbox request decoding for the separate SFRA memory writer."""

from __future__ import annotations

import json
import math
import os
import re
import stat
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

# Cache platform capabilities before tests or callers monkeypatch os.open/os.stat.
_SUPPORTS_OPEN_DIR_FD = os.open in getattr(os, "supports_dir_fd", set())
_SUPPORTS_STAT_DIR_FD = os.stat in getattr(os, "supports_dir_fd", set())

from .canonical import content_digest
from .store import AppendResult, MemoryStore

MAX_REQUEST_BYTES = 512 * 1024
MAX_PAYLOAD_BYTES = 20 * 1024 * 1024
_MAX_SENSITIVE_SCAN_DEPTH = 64
_MAX_SENSITIVE_SCAN_ITEMS = 100_000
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


def _reject_non_finite_json_constant(token: str) -> None:
    raise MemoryWriteRequestError(
        f"JSON input contains a non-standard numeric constant: {token}"
    )


def _parse_finite_json_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise MemoryWriteRequestError(
            "JSON input contains a non-finite floating-point number"
        )
    return value


def _scan_sensitive_value(value: Any) -> None:
    """Reject credential material with a bounded, non-recursive JSON walk."""
    pending: list[tuple[Any, int]] = [(value, 0)]
    visited = 0
    while pending:
        current, depth = pending.pop()
        visited += 1
        if visited > _MAX_SENSITIVE_SCAN_ITEMS:
            raise MemoryWriteRequestError(
                "record exceeds the configured sensitive-data scan item limit"
            )
        if depth > _MAX_SENSITIVE_SCAN_DEPTH:
            raise MemoryWriteRequestError(
                "record exceeds the configured sensitive-data scan depth limit"
            )
        if isinstance(current, Mapping):
            if len(current) > _MAX_SENSITIVE_SCAN_ITEMS - visited - len(pending):
                raise MemoryWriteRequestError(
                    "record exceeds the configured sensitive-data scan item limit"
                )
            for key, child in current.items():
                if isinstance(key, str) and _CREDENTIAL_KEY_RE.search(key):
                    raise MemoryWriteRequestError("record contains a credential-like field")
                pending.append((child, depth + 1))
        elif isinstance(current, list):
            if len(current) > _MAX_SENSITIVE_SCAN_ITEMS - visited - len(pending):
                raise MemoryWriteRequestError(
                    "record exceeds the configured sensitive-data scan item limit"
                )
            pending.extend((child, depth + 1) for child in current)
        elif isinstance(current, str) and _SECRET_TEXT_RE.search(current):
            raise MemoryWriteRequestError("record contains high-confidence credential material")


def _scan_sensitive_bytes(payload: bytes) -> None:
    if _SECRET_BYTES_RE.search(payload):
        raise MemoryWriteRequestError("payload contains high-confidence credential material")


class MemoryWriteRequestError(ValueError):
    """An inbox write request is malformed, unauthenticated or unsafe."""


def _relative_inbox_parts(path: Path, root: Path) -> tuple[str, ...]:
    """Resolve an inbox input lexically, without following filesystem links."""
    root_absolute = root.absolute()
    candidate = path if path.is_absolute() else Path.cwd() / path
    try:
        relative = candidate.absolute().relative_to(root_absolute)
    except ValueError:
        raise MemoryWriteRequestError("inbox input is outside the configured root") from None
    parts = relative.parts
    if (
        len(parts) not in {1, 2}
        or any(part in {"", ".", ".."} for part in parts)
        or (
            len(parts) == 2
            and parts[0] not in {"requests", "payloads", "state"}
        )
    ):
        raise MemoryWriteRequestError("inbox input path is outside the v1 file layout")
    return parts


def _directory_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )


def _stat_signature(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _open_pinned_directory(root: Path) -> int:
    """Open every root path component with O_NOFOLLOW and return its pinned FD."""
    if (
        not _SUPPORTS_OPEN_DIR_FD
        or not _SUPPORTS_STAT_DIR_FD
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
    ):
        raise MemoryWriteRequestError(
            "safe descriptor-relative inbox reads are unavailable on this platform"
        )
    absolute = root.absolute()
    parts = absolute.parts
    if not absolute.is_absolute() or not parts:
        raise MemoryWriteRequestError("inbox root path is invalid")
    flags = _directory_flags()
    descriptor: int | None = None
    try:
        descriptor = os.open(absolute.anchor or os.path.sep, flags)
        for part in parts[1:]:
            child = os.open(part, flags, dir_fd=descriptor)
            try:
                opened = os.fstat(child)
                named = os.stat(part, dir_fd=descriptor, follow_symlinks=False)
                if (
                    not stat.S_ISDIR(opened.st_mode)
                    or not stat.S_ISDIR(named.st_mode)
                    or stat.S_ISLNK(named.st_mode)
                    or (opened.st_dev, opened.st_ino)
                    != (named.st_dev, named.st_ino)
                ):
                    raise MemoryWriteRequestError(
                        "inbox root path changed or contains a symlink"
                    )
            except Exception:
                os.close(child)
                raise
            os.close(descriptor)
            descriptor = child
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise MemoryWriteRequestError("inbox root is not a directory")
        result = descriptor
        descriptor = None
        return result
    except MemoryWriteRequestError:
        raise
    except OSError:
        raise MemoryWriteRequestError(
            "inbox root path changed or contains a symlink"
        ) from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _verify_pinned_root(root: Path, root_descriptor: int) -> None:
    """Fail if the lexical root path no longer names the directory held by the FD."""
    try:
        opened = os.fstat(root_descriptor)
        named_descriptor = _open_pinned_directory(root)
        try:
            named = os.fstat(named_descriptor)
        finally:
            os.close(named_descriptor)
    except MemoryWriteRequestError:
        raise MemoryWriteRequestError(
            "inbox root changed while reading an inbox file"
        ) from None
    except OSError:
        raise MemoryWriteRequestError(
            "inbox root changed while reading an inbox file"
        ) from None
    if (
        not stat.S_ISDIR(opened.st_mode)
        or not stat.S_ISDIR(named.st_mode)
        or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
    ):
        raise MemoryWriteRequestError(
            "inbox root changed while reading an inbox file"
        )


def _open_pinned_child_directory(
    root_descriptor: int,
    name: str,
) -> tuple[int, tuple[int, int, int, int, int, int]]:
    """Pin one allowlisted inbox subdirectory relative to the already pinned root."""
    if name not in {"requests", "payloads", "state"}:
        raise MemoryWriteRequestError("inbox subdirectory name is not allowed")
    descriptor = -1
    try:
        descriptor = os.open(name, _directory_flags(), dir_fd=root_descriptor)
        opened = os.fstat(descriptor)
        named = os.stat(name, dir_fd=root_descriptor, follow_symlinks=False)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(named.st_mode)
            or stat.S_ISLNK(named.st_mode)
            or _stat_signature(opened) != _stat_signature(named)
        ):
            raise MemoryWriteRequestError("inbox subdirectory changed or is unsafe")
        result = descriptor
        descriptor = -1
        return result, _stat_signature(opened)
    except MemoryWriteRequestError:
        raise
    except OSError:
        raise MemoryWriteRequestError("inbox subdirectory changed or is unsafe") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _open_optional_pinned_child_directory(
    root_descriptor: int,
    name: str,
) -> tuple[int, tuple[int, int, int, int, int, int]] | None:
    """Open an optional inbox subdirectory, rejecting non-directory entries."""
    try:
        named = os.stat(name, dir_fd=root_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        raise MemoryWriteRequestError("inbox subdirectory cannot be inspected safely") from None
    if not stat.S_ISDIR(named.st_mode) or stat.S_ISLNK(named.st_mode):
        raise MemoryWriteRequestError("inbox subdirectory is not a regular directory")
    return _open_pinned_child_directory(root_descriptor, name)


def _verify_pinned_child_directory(
    root_descriptor: int,
    name: str,
    descriptor: int,
    expected_signature: tuple[int, int, int, int, int, int],
) -> None:
    """Verify that both the held FD and the root entry still name the original directory."""
    try:
        opened = os.fstat(descriptor)
        named = os.stat(name, dir_fd=root_descriptor, follow_symlinks=False)
    except OSError:
        raise MemoryWriteRequestError("inbox subdirectory changed during the operation") from None
    if (
        not stat.S_ISDIR(opened.st_mode)
        or not stat.S_ISDIR(named.st_mode)
        or stat.S_ISLNK(named.st_mode)
        or _stat_signature(opened) != expected_signature
        or _stat_signature(named) != expected_signature
    ):
        raise MemoryWriteRequestError("inbox subdirectory changed during the operation")


def _verify_pinned_read_directories(
    root: Path,
    root_descriptor: int,
    root_signature: tuple[int, int, int, int, int, int],
    parent_descriptors: Mapping[str, int],
    parent_signatures: Mapping[str, tuple[int, int, int, int, int, int]],
) -> None:
    """Verify the root and every subdirectory pinned for one multi-file read."""
    if _stat_signature(os.fstat(root_descriptor)) != root_signature:
        raise MemoryWriteRequestError("inbox root changed during the operation")
    _verify_pinned_root(root, root_descriptor)
    for name, descriptor in parent_descriptors.items():
        expected = parent_signatures.get(name)
        if expected is None:
            raise MemoryWriteRequestError("inbox subdirectory snapshot is incomplete")
        _verify_pinned_child_directory(root_descriptor, name, descriptor, expected)


def _read_regular_file(
    path: Path,
    root: Path,
    *,
    max_bytes: int,
    root_descriptor: int | None = None,
    expected_root_signature: tuple[int, int, int, int, int, int] | None = None,
    parent_descriptors: Mapping[str, int] | None = None,
    parent_signatures: Mapping[str, tuple[int, int, int, int, int, int]] | None = None,
) -> bytes:
    """Read one bounded inbox file through pinned, no-follow directory descriptors."""
    parts = _relative_inbox_parts(path, root)
    owned_root = root_descriptor is None
    if owned_root:
        root_descriptor = _open_pinned_directory(root)
    assert root_descriptor is not None
    parent_descriptor = -1
    file_descriptor = -1
    parent_chain_signatures: list[
        tuple[str, tuple[int, int, int, int, int, int]]
    ] = []
    try:
        _verify_pinned_root(root, root_descriptor)
        root_signature = _stat_signature(os.fstat(root_descriptor))
        if expected_root_signature is not None and root_signature != expected_root_signature:
            raise MemoryWriteRequestError("inbox root changed during the operation")
        parent_descriptor = os.dup(root_descriptor)
        for directory_index, directory_name in enumerate(parts[:-1]):
            if (
                directory_index == 0
                and parent_descriptors is not None
                and directory_name in parent_descriptors
            ):
                child_descriptor = os.dup(parent_descriptors[directory_name])
                try:
                    opened_directory = os.fstat(child_descriptor)
                    named_directory = os.stat(
                        directory_name,
                        dir_fd=root_descriptor,
                        follow_symlinks=False,
                    )
                    expected_parent = (
                        parent_signatures.get(directory_name)
                        if parent_signatures is not None
                        else None
                    )
                    if (
                        expected_parent is None
                        or not stat.S_ISDIR(opened_directory.st_mode)
                        or not stat.S_ISDIR(named_directory.st_mode)
                        or stat.S_ISLNK(named_directory.st_mode)
                        or _stat_signature(opened_directory) != expected_parent
                        or _stat_signature(named_directory) != expected_parent
                    ):
                        raise MemoryWriteRequestError(
                            "pinned inbox input directory changed or is unsafe"
                        )
                    parent_chain_signatures.append(
                        (directory_name, _stat_signature(opened_directory))
                    )
                except Exception:
                    os.close(child_descriptor)
                    raise
            else:
                try:
                    child_descriptor = os.open(
                        directory_name,
                        _directory_flags(),
                        dir_fd=parent_descriptor,
                    )
                except OSError:
                    raise MemoryWriteRequestError(
                        "inbox input directory changed or is unsafe"
                    ) from None
                try:
                    opened_directory = os.fstat(child_descriptor)
                    named_directory = os.stat(
                        directory_name,
                        dir_fd=parent_descriptor,
                        follow_symlinks=False,
                    )
                    if (
                        not stat.S_ISDIR(opened_directory.st_mode)
                        or not stat.S_ISDIR(named_directory.st_mode)
                        or stat.S_ISLNK(named_directory.st_mode)
                        or _stat_signature(opened_directory)
                        != _stat_signature(named_directory)
                    ):
                        raise MemoryWriteRequestError(
                            "inbox input directory changed or is unsafe"
                        )
                    parent_chain_signatures.append(
                        (directory_name, _stat_signature(opened_directory))
                    )
                except Exception:
                    os.close(child_descriptor)
                    raise
            os.close(parent_descriptor)
            parent_descriptor = child_descriptor

        file_name = parts[-1]
        file_flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        file_descriptor = os.open(
            file_name,
            file_flags,
            dir_fd=parent_descriptor,
        )
        before = os.fstat(file_descriptor)
        named_before = os.stat(
            file_name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        if (
            not stat.S_ISREG(before.st_mode)
            or not stat.S_ISREG(named_before.st_mode)
            or stat.S_ISLNK(named_before.st_mode)
            or before.st_nlink != 1
            or named_before.st_nlink != 1
            or _stat_signature(before) != _stat_signature(named_before)
        ):
            raise MemoryWriteRequestError("inbox input is not a stable regular file")
        if before.st_size <= 0 or before.st_size > max_bytes:
            raise MemoryWriteRequestError("inbox input size is outside the configured limit")

        chunks: list[bytes] = []
        total_bytes = 0
        while total_bytes <= max_bytes:
            requested = min(64 * 1024, max_bytes + 1 - total_bytes)
            chunk = os.read(file_descriptor, requested)
            if not chunk:
                break
            chunks.append(chunk)
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise MemoryWriteRequestError(
                    "inbox input size is outside the configured limit"
                )

        after = os.fstat(file_descriptor)
        named_after = os.stat(
            file_name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        if (
            total_bytes <= 0
            or total_bytes != after.st_size
            or after.st_nlink != 1
            or named_after.st_nlink != 1
            or _stat_signature(after) != _stat_signature(before)
            or _stat_signature(named_after) != _stat_signature(before)
        ):
            raise MemoryWriteRequestError("inbox input changed while it was being read")

        # Re-open every intermediate directory from the pinned root after
        # reading. Keeping only the final parent FD is not enough: an ancestor
        # can be renamed and replaced while the file descriptor remains valid.
        verification_parent = os.dup(root_descriptor)
        try:
            for directory_name, expected_signature in parent_chain_signatures:
                child_descriptor = -1
                try:
                    child_descriptor = os.open(
                        directory_name,
                        _directory_flags(),
                        dir_fd=verification_parent,
                    )
                    opened_directory = os.fstat(child_descriptor)
                    named_directory = os.stat(
                        directory_name,
                        dir_fd=verification_parent,
                        follow_symlinks=False,
                    )
                    if (
                        not stat.S_ISDIR(opened_directory.st_mode)
                        or not stat.S_ISDIR(named_directory.st_mode)
                        or stat.S_ISLNK(named_directory.st_mode)
                        or _stat_signature(opened_directory) != expected_signature
                        or _stat_signature(named_directory) != expected_signature
                    ):
                        raise MemoryWriteRequestError(
                            "inbox input directory changed while the file was being read"
                        )
                    previous_parent = verification_parent
                    verification_parent = child_descriptor
                    child_descriptor = -1
                    os.close(previous_parent)
                finally:
                    if child_descriptor >= 0:
                        os.close(child_descriptor)
        except OSError:
            raise MemoryWriteRequestError(
                "inbox input directory changed while the file was being read"
            ) from None
        finally:
            os.close(verification_parent)
        if _stat_signature(os.fstat(root_descriptor)) != root_signature:
            raise MemoryWriteRequestError("inbox root changed while the file was being read")
        _verify_pinned_root(root, root_descriptor)
        return b"".join(chunks)
    except MemoryWriteRequestError:
        raise
    except OSError:
        raise MemoryWriteRequestError(
            "inbox input could not be opened or read safely"
        ) from None
    finally:
        if file_descriptor >= 0:
            os.close(file_descriptor)
        if parent_descriptor >= 0:
            os.close(parent_descriptor)
        if owned_root:
            os.close(root_descriptor)




def _schema() -> dict[str, Any]:
    schema_path = Path(__file__).with_name("schemas") / "write-request-v1.schema.json"
    try:
        value = json.loads(schema_path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(value)
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        SchemaError,
        RecursionError,
        ValueError,
    ):
        raise MemoryWriteRequestError("write request schema is missing or invalid") from None
    if not isinstance(value, dict):
        raise MemoryWriteRequestError("write request schema must be an object")
    return value


def _parse_json_object(raw: bytes, label: str) -> dict[str, Any]:
    if type(raw) is not bytes:
        raise MemoryWriteRequestError(
            f"{label} is not exact built-in bytes"
        )
    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_non_finite_json_constant,
            parse_float=_parse_finite_json_float,
        )
    except MemoryWriteRequestError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise MemoryWriteRequestError(f"{label} is not valid UTF-8 JSON") from None
    except (RecursionError, ValueError):
        raise MemoryWriteRequestError(
            f"{label} exceeds the configured JSON decoding limits"
        ) from None
    if not isinstance(value, dict):
        raise MemoryWriteRequestError(f"{label} must contain a JSON object")
    return value


def _load_payload(
    payload_ref: Mapping[str, Any],
    inbox_root: Path,
    *,
    root_descriptor: int | None = None,
    expected_root_signature: tuple[int, int, int, int, int, int] | None = None,
    parent_descriptors: Mapping[str, int] | None = None,
    parent_signatures: Mapping[str, tuple[int, int, int, int, int, int]] | None = None,
) -> bytes:
    relative_path = payload_ref.get("path")
    if type(relative_path) is not str or not _PAYLOAD_PATH_RE.fullmatch(relative_path):
        raise MemoryWriteRequestError("payload path is not content-addressed")
    relative = Path(relative_path)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise MemoryWriteRequestError("payload path contains an unsafe component")
    payload = _read_regular_file(
        inbox_root / relative,
        inbox_root,
        max_bytes=MAX_PAYLOAD_BYTES,
        root_descriptor=root_descriptor,
        expected_root_signature=expected_root_signature,
        parent_descriptors=parent_descriptors,
        parent_signatures=parent_signatures,
    )
    if type(payload) is not bytes:
        raise MemoryWriteRequestError(
            "payload file is not exact built-in bytes"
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
    """Validate one inbox request while pinning its root for request/payload reads."""
    if authenticated_actor != "yeatu":
        raise MemoryWriteRequestError("memory inbox writer accepts only the repository owner")
    root = Path(inbox_root)
    root_descriptor = _open_pinned_directory(root)
    parent_descriptors: dict[str, int] = {}
    parent_signatures: dict[str, tuple[int, int, int, int, int, int]] = {}
    try:
        root_signature = _stat_signature(os.fstat(root_descriptor))
        requests_descriptor, requests_signature = _open_pinned_child_directory(
            root_descriptor, "requests"
        )
        parent_descriptors["requests"] = requests_descriptor
        parent_signatures["requests"] = requests_signature
        optional_payloads = _open_optional_pinned_child_directory(
            root_descriptor, "payloads"
        )
        if optional_payloads is not None:
            payloads_descriptor, payloads_signature = optional_payloads
            parent_descriptors["payloads"] = payloads_descriptor
            parent_signatures["payloads"] = payloads_signature
        return _process_write_request_pinned(
            request_file,
            inbox_root=root,
            root_descriptor=root_descriptor,
            root_signature=root_signature,
            parent_descriptors=parent_descriptors,
            parent_signatures=parent_signatures,
            store=store,
            authenticated_actor=authenticated_actor,
        )
    finally:
        for descriptor in parent_descriptors.values():
            os.close(descriptor)
        os.close(root_descriptor)


def _process_write_request_pinned(
    request_file: str | Path,
    *,
    inbox_root: Path,
    root_descriptor: int,
    root_signature: tuple[int, int, int, int, int, int],
    parent_descriptors: dict[str, int],
    parent_signatures: dict[str, tuple[int, int, int, int, int, int]],
    store: MemoryStore,
    authenticated_actor: str,
) -> AppendResult:
    root = inbox_root
    file_path = Path(request_file)
    relative_parts = _relative_inbox_parts(file_path, root)
    relative_request = Path(*relative_parts)
    if (
        len(relative_parts) != 2
        or relative_parts[0] != "requests"
        or relative_request.suffix != ".json"
    ):
        raise MemoryWriteRequestError("request file must be requests/<request-id>.json")
    raw = _read_regular_file(
        file_path,
        root,
        max_bytes=MAX_REQUEST_BYTES,
        root_descriptor=root_descriptor,
        expected_root_signature=root_signature,
        parent_descriptors=parent_descriptors,
        parent_signatures=parent_signatures,
    )
    request = _parse_json_object(raw, "write request")
    try:
        Draft202012Validator(
            _schema(),
            format_checker=FormatChecker(),
        ).validate(request)
    except (ValidationError, RecursionError):
        raise MemoryWriteRequestError("write request does not match the v1 contract") from None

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
    if payload_ref is not None:
        # Pin payloads before reading the request, just like requests/. A
        # directory created or replaced after request parsing is not trusted.
        if "payloads" not in parent_descriptors:
            raise MemoryWriteRequestError("payload directory was not present when the inbox was pinned")
        _verify_pinned_read_directories(
            root,
            root_descriptor,
            root_signature,
            parent_descriptors,
            parent_signatures,
        )
        payload = _load_payload(
            payload_ref,
            root,
            root_descriptor=root_descriptor,
            expected_root_signature=root_signature,
            parent_descriptors=parent_descriptors,
            parent_signatures=parent_signatures,
        )
    else:
        payload = None
    # No Store dispatch is allowed until every directory used by this request
    # still names the descriptor pinned at operation start.
    _verify_pinned_read_directories(
        root,
        root_descriptor,
        root_signature,
        parent_descriptors,
        parent_signatures,
    )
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
                type(record.get("taxonomy_id")) is not str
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
                    parse_constant=_reject_non_finite_json_constant,
                    parse_float=_parse_finite_json_float,
                )
            except MemoryWriteRequestError:
                raise
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
                raise MemoryWriteRequestError("interaction transcript payload is not valid JSON") from None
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
            or type(source_binding.get("commit_sha")) is not str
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
