"""Immutable inbox planning with explicit, append-only request rejection records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat
from typing import Any


_REQUEST_RE = re.compile(r"^requests/([A-Za-z0-9][A-Za-z0-9._-]{0,127})\.json$")
_PAYLOAD_RE = re.compile(r"^payloads/[0-9a-f]{64}\.bin$")
_REJECTION_RE = re.compile(r"^rejections/([A-Za-z0-9][A-Za-z0-9._-]{0,127})\.json$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ALLOWED_REASON_CODES = frozenset({
    "payload_digest_mismatch",
    "request_validation_failed",
    "superseded",
    "owner_cancelled",
})
_MAX_REJECTION_BYTES = 4096
_MAX_INBOX_TREE_ENTRIES = 10_000
# Capture platform capabilities at import time. Tests and instrumentation may
# wrap os.open/os.stat later; replacing those callables must not make a
# supported dir_fd operation appear unsupported.
_OS_OPEN_SUPPORTS_DIR_FD = os.open in getattr(os, "supports_dir_fd", set())
_OS_STAT_SUPPORTS_DIR_FD = os.stat in getattr(os, "supports_dir_fd", set())


class InboxPlanError(ValueError):
    """The immutable inbox tree or a rejection record violates its contract."""


@dataclass(frozen=True, slots=True)
class InboxPlan:
    """Bounded list of pending request paths and explicitly rejected IDs."""

    pending_requests: tuple[str, ...]
    rejected_request_ids: tuple[str, ...]


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InboxPlanError("rejection JSON contains duplicate object keys")
        result[key] = value
    return result


def _read_bounded_rejection_text(
    path: Path,
    inbox_root: Path,
    expected_root_identity: tuple[int, int],
) -> str:
    """Read one rejection record beneath a pinned inbox-root directory."""
    def metadata_signature(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
        return (
            value.st_dev,
            value.st_ino,
            value.st_mode,
            value.st_size,
            value.st_mtime_ns,
            value.st_ctime_ns,
        )

    try:
        relative = path.relative_to(inbox_root).as_posix()
    except ValueError:
        raise InboxPlanError(
            "rejection record is outside the validated inbox root"
        ) from None
    match = _REJECTION_RE.fullmatch(relative)
    if match is None:
        raise InboxPlanError("rejection record path is outside the v1 inbox layout")

    if (
        not _OS_OPEN_SUPPORTS_DIR_FD
        or not _OS_STAT_SUPPORTS_DIR_FD
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
    ):
        raise InboxPlanError(
            "safe relative rejection reads are unavailable on this platform"
        )

    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory_flags |= getattr(os, "O_NONBLOCK", 0)
    file_flags = os.O_RDONLY | os.O_NOFOLLOW
    file_flags |= getattr(os, "O_NONBLOCK", 0)
    root_descriptor: int | None = None
    parent_descriptor: int | None = None
    descriptor: int | None = None
    file_name = match.group(1) + ".json"
    try:
        # Pin the root itself before opening any descendant. Opening the
        # rejections path by pathname alone would still follow a replaced
        # inbox-root symlink because O_NOFOLLOW only protects the last part.
        try:
            root_descriptor = os.open(inbox_root, directory_flags)
        except OSError:
            raise InboxPlanError(
                "inbox root changed or is unavailable during rejection read"
            ) from None
        opened_root = os.fstat(root_descriptor)
        if (
            not stat.S_ISDIR(opened_root.st_mode)
            or (opened_root.st_dev, opened_root.st_ino) != expected_root_identity
        ):
            raise InboxPlanError(
                "inbox root changed or is unavailable during rejection read"
            )
        try:
            named_root = inbox_root.lstat()
        except OSError:
            raise InboxPlanError(
                "inbox root changed or is unavailable during rejection read"
            ) from None
        if (
            stat.S_ISLNK(named_root.st_mode)
            or not stat.S_ISDIR(named_root.st_mode)
            or (named_root.st_dev, named_root.st_ino) != expected_root_identity
        ):
            raise InboxPlanError(
                "inbox root changed or is unavailable during rejection read"
            )

        try:
            parent_descriptor = os.open(
                "rejections",
                directory_flags,
                dir_fd=root_descriptor,
            )
        except OSError:
            raise InboxPlanError(
                "rejection record directory must be a regular directory"
            ) from None
        opened_parent = os.fstat(parent_descriptor)
        if not stat.S_ISDIR(opened_parent.st_mode):
            raise InboxPlanError("rejection record directory must be a regular directory")
        try:
            named_parent = os.stat(
                "rejections",
                dir_fd=root_descriptor,
                follow_symlinks=False,
            )
        except OSError:
            raise InboxPlanError(
                "rejection record directory must be a regular directory"
            ) from None
        if (
            stat.S_ISLNK(named_parent.st_mode)
            or not stat.S_ISDIR(named_parent.st_mode)
            or (named_parent.st_dev, named_parent.st_ino)
            != (opened_parent.st_dev, opened_parent.st_ino)
        ):
            raise InboxPlanError("rejection record directory must be a regular directory")

        try:
            descriptor = os.open(
                file_name,
                file_flags,
                dir_fd=parent_descriptor,
            )
        except OSError:
            raise InboxPlanError("rejection record must be a regular file") from None
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise InboxPlanError("rejection record must be a regular file")
        if opened.st_size <= 0 or opened.st_size > _MAX_REJECTION_BYTES:
            raise InboxPlanError(
                "rejection record size is outside the configured limit"
            )

        try:
            named = os.stat(
                file_name,
                dir_fd=parent_descriptor,
                follow_symlinks=False,
            )
        except OSError:
            raise InboxPlanError("rejection record must be a regular file") from None
        if (
            stat.S_ISLNK(named.st_mode)
            or not stat.S_ISREG(named.st_mode)
            or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
        ):
            raise InboxPlanError("rejection record must be a regular file")
        if named.st_size <= 0 or named.st_size > _MAX_REJECTION_BYTES:
            raise InboxPlanError(
                "rejection record size is outside the configured limit"
            )
        if named.st_size != opened.st_size:
            raise InboxPlanError(
                "rejection record changed during bounded read"
            )

        raw = bytearray()
        while len(raw) <= _MAX_REJECTION_BYTES:
            remaining = (_MAX_REJECTION_BYTES + 1) - len(raw)
            try:
                chunk = os.read(descriptor, remaining)
            except OSError:
                raise InboxPlanError("rejection record could not be read safely") from None
            if not chunk:
                break
            raw.extend(chunk)
        if not raw or len(raw) > _MAX_REJECTION_BYTES:
            raise InboxPlanError(
                "rejection record size is outside the configured limit"
            )

        try:
            opened_after = os.fstat(descriptor)
            named_after = os.stat(
                file_name,
                dir_fd=parent_descriptor,
                follow_symlinks=False,
            )
            parent_named_after = os.stat(
                "rejections",
                dir_fd=root_descriptor,
                follow_symlinks=False,
            )
            root_named_after = inbox_root.lstat()
        except OSError:
            raise InboxPlanError(
                "rejection record or inbox root changed during bounded read"
            ) from None
        if (
            metadata_signature(opened_after) != metadata_signature(opened)
            or metadata_signature(named_after) != metadata_signature(opened)
            or not stat.S_ISREG(named_after.st_mode)
            or stat.S_ISLNK(named_after.st_mode)
            or not stat.S_ISDIR(parent_named_after.st_mode)
            or stat.S_ISLNK(parent_named_after.st_mode)
            or (parent_named_after.st_dev, parent_named_after.st_ino)
            != (opened_parent.st_dev, opened_parent.st_ino)
            or stat.S_ISLNK(root_named_after.st_mode)
            or not stat.S_ISDIR(root_named_after.st_mode)
            or (root_named_after.st_dev, root_named_after.st_ino)
            != expected_root_identity
            or len(raw) != opened.st_size
        ):
            raise InboxPlanError(
                "rejection record or inbox root changed during bounded read"
            )
        try:
            return bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise InboxPlanError("rejection record is not valid UTF-8 JSON") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if parent_descriptor is not None:
            os.close(parent_descriptor)
        if root_descriptor is not None:
            os.close(root_descriptor)


def _load_rejection(
    path: Path,
    expected_id: str,
    inbox_root: Path,
    expected_root_identity: tuple[int, int],
) -> dict[str, Any]:
    try:
        raw = _read_bounded_rejection_text(
            path,
            inbox_root,
            expected_root_identity,
        )
        value = json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_pairs,
        )
    except InboxPlanError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise InboxPlanError("rejection record is not valid UTF-8 JSON") from None
    except (RecursionError, ValueError):
        raise InboxPlanError("rejection record exceeds the configured JSON decoding limits") from None
    if not isinstance(value, dict):
        raise InboxPlanError("rejection record must be a JSON object")
    expected_fields = {
        "format",
        "schema_version",
        "request_id",
        "rejected_at",
        "reason_code",
        "replacement_request_id",
    }
    if set(value) != expected_fields:
        raise InboxPlanError("rejection record fields do not match the v1 contract")
    if (
        type(value.get("format")) is not str
        or value.get("format") != "sfra.memory.inbox-rejection.v1"
        or type(value.get("schema_version")) is not int
        or value.get("schema_version") != 1
    ):
        raise InboxPlanError("unsupported inbox rejection format")
    request_id = value.get("request_id")
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id) or request_id != expected_id:
        raise InboxPlanError("rejection filename and request_id differ")
    rejected_at = value.get("rejected_at")
    if not isinstance(rejected_at, str):
        raise InboxPlanError("rejected_at must be an ISO 8601 timestamp")
    try:
        timestamp = datetime.fromisoformat(rejected_at.replace("Z", "+00:00"))
    except ValueError:
        raise InboxPlanError("rejected_at must be an ISO 8601 timestamp") from None
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise InboxPlanError("rejected_at must include a timezone")
    reason_code = value.get("reason_code")
    if not isinstance(reason_code, str) or reason_code not in _ALLOWED_REASON_CODES:
        raise InboxPlanError("rejection reason_code is unsupported")
    replacement = value.get("replacement_request_id")
    if (
        not isinstance(replacement, str)
        or not _REQUEST_ID_RE.fullmatch(replacement)
        or replacement == request_id
    ):
        raise InboxPlanError("replacement_request_id is invalid")
    return value


def build_inbox_plan(inbox_root: str | Path) -> InboxPlan:
    """Validate the bounded append-only inbox and exclude explicitly rejected requests.

    Rejection records are immutable owner-authored tombstones. They never delete or
    rewrite the original request or payload. Each tombstone must name an existing
    request and a distinct replacement request that is present and not rejected.
    """
    root = Path(inbox_root).absolute()
    for parent in (root, *root.parents):
        if parent.is_symlink():
            raise InboxPlanError("inbox root path must not contain symlinks")
    try:
        root_metadata = root.lstat()
    except OSError:
        raise InboxPlanError("inbox v1 root is missing or unsafe") from None
    if stat.S_ISLNK(root_metadata.st_mode) or not stat.S_ISDIR(root_metadata.st_mode):
        raise InboxPlanError("inbox v1 root is missing or unsafe")
    expected_root_identity = (root_metadata.st_dev, root_metadata.st_ino)

    requests: dict[str, str] = {}
    rejection_paths: dict[str, Path] = {}
    allowed_directories = {"requests", "payloads", "rejections"}
    tree_entries: list[Path] = []
    try:
        tree_iterator = iter(root.rglob("*"))
    except OSError:
        raise InboxPlanError("inbox tree could not be enumerated safely") from None
    while True:
        try:
            path = next(tree_iterator)
        except StopIteration:
            break
        except OSError:
            # Directory traversal is lazy. Normalize failures raised after
            # earlier entries have already been observed; do not sort or
            # publish a partial inbox plan.
            raise InboxPlanError("inbox tree could not be enumerated safely") from None
        # The v1 layout has at most one allowlisted directory and one file.
        # Reject the first over-depth entry before retaining it or requesting
        # the iterator's next item (which would descend further).
        if len(path.relative_to(root).parts) > 2:
            raise InboxPlanError(
                "inbox tree exceeds the configured directory-depth limit of 2"
            )
        if len(tree_entries) >= _MAX_INBOX_TREE_ENTRIES:
            raise InboxPlanError(
                "inbox tree entry count exceeds the bounded per-run limit of "
                f"{_MAX_INBOX_TREE_ENTRIES}"
            )
        tree_entries.append(path)

    try:
        root_after_walk = root.lstat()
    except OSError:
        raise InboxPlanError("inbox root changed during tree enumeration") from None
    if (
        stat.S_ISLNK(root_after_walk.st_mode)
        or not stat.S_ISDIR(root_after_walk.st_mode)
        or (root_after_walk.st_dev, root_after_walk.st_ino) != expected_root_identity
    ):
        raise InboxPlanError("inbox root changed during tree enumeration")

    # Bound materialization first, then sort only the bounded inventory so
    # validation errors and the resulting plan remain deterministic.
    for path in sorted(tree_entries):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise InboxPlanError("inbox tree contains a symlink")
        if path.is_dir():
            if relative not in allowed_directories:
                raise InboxPlanError("inbox tree contains an unexpected directory")
            continue
        if not path.is_file():
            raise InboxPlanError("inbox tree contains a non-regular entry")
        if relative == "README.md":
            continue
        request_match = _REQUEST_RE.fullmatch(relative)
        rejection_match = _REJECTION_RE.fullmatch(relative)
        if request_match:
            request_id = request_match.group(1)
            if request_id in requests:
                raise InboxPlanError("inbox contains a duplicate request ID")
            requests[request_id] = relative
        elif rejection_match:
            request_id = rejection_match.group(1)
            if request_id in rejection_paths:
                raise InboxPlanError("inbox contains a duplicate rejection ID")
            rejection_paths[request_id] = path
        elif _PAYLOAD_RE.fullmatch(relative):
            continue
        else:
            raise InboxPlanError("inbox tree contains a file outside the v1 allowlist")

    if len(requests) > 500:
        raise InboxPlanError("inbox request count exceeds the bounded per-run limit of 500")
    if len(rejection_paths) > 500:
        raise InboxPlanError("inbox rejection count exceeds the bounded per-run limit of 500")

    rejections: dict[str, dict[str, Any]] = {}
    for request_id, path in sorted(rejection_paths.items()):
        if request_id not in requests:
            raise InboxPlanError("rejection record points to a missing request")
        rejection = _load_rejection(
            path,
            request_id,
            root,
            expected_root_identity,
        )
        rejections[request_id] = rejection

    for request_id, rejection in rejections.items():
        replacement = rejection["replacement_request_id"]
        if replacement not in requests:
            raise InboxPlanError("rejection replacement request is missing")
        if replacement in rejections:
            raise InboxPlanError("rejection replacement request is itself rejected")

    pending = tuple(
        requests[request_id]
        for request_id in sorted(requests)
        if request_id not in rejections
    )
    try:
        root_before_return = root.lstat()
    except OSError:
        raise InboxPlanError("inbox root changed during plan construction") from None
    if (
        stat.S_ISLNK(root_before_return.st_mode)
        or not stat.S_ISDIR(root_before_return.st_mode)
        or (root_before_return.st_dev, root_before_return.st_ino) != expected_root_identity
    ):
        raise InboxPlanError("inbox root changed during plan construction")
    return InboxPlan(
        pending_requests=pending,
        rejected_request_ids=tuple(sorted(rejections)),
    )
