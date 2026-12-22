"""Immutable inbox planning with explicit, append-only request rejection records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import math
from pathlib import Path
import re
from typing import Any

from .write_request import MemoryWriteRequestError, _read_regular_file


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


def _reject_non_finite_constant(token: str) -> None:
    raise ValueError(f"rejection JSON contains a non-standard numeric constant: {token}")


def _parse_finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("rejection JSON contains a non-finite floating-point number")
    return value


def _load_rejection(
    path: Path,
    expected_id: str,
    inbox_root: Path,
) -> dict[str, Any]:
    try:
        raw = _read_regular_file(
            path,
            inbox_root,
            max_bytes=_MAX_REJECTION_BYTES,
        )
    except MemoryWriteRequestError:
        raise InboxPlanError(
            "rejection record is unsafe or exceeds the configured size limit"
        ) from None
    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_non_finite_constant,
            parse_float=_parse_finite_float,
        )
    except InboxPlanError:
        raise
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        RecursionError,
        ValueError,
    ):
        raise InboxPlanError(
            "rejection record is not valid UTF-8 JSON or exceeds parser bounds"
        ) from None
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
    if value.get("format") != "sfra.memory.inbox-rejection.v1" or value.get("schema_version") != 1:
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
    if timestamp.tzinfo is None:
        raise InboxPlanError("rejected_at must include a timezone")
    if value.get("reason_code") not in _ALLOWED_REASON_CODES:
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
    root = Path(inbox_root)
    if root.is_symlink() or not root.is_dir():
        raise InboxPlanError("inbox v1 root is missing or unsafe")
    absolute = root.absolute()
    for parent in (absolute, *absolute.parents):
        if parent.exists() and parent.is_symlink():
            raise InboxPlanError("inbox root path must not contain symlinks")

    requests: dict[str, str] = {}
    rejection_paths: dict[str, Path] = {}
    allowed_directories = {"requests", "payloads", "rejections"}
    for path in sorted(root.rglob("*")):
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
        rejection = _load_rejection(path, request_id, root)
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
    return InboxPlan(
        pending_requests=pending,
        rejected_request_ids=tuple(sorted(rejections)),
    )
