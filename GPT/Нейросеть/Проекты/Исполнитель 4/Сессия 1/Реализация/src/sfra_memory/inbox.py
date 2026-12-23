"""Immutable inbox planning with explicit, append-only request rejection records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import math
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
_OS_SCANDIR_SUPPORTS_FD = os.scandir in getattr(os, "supports_fd", set())


class InboxPlanError(ValueError):
    """The immutable inbox tree or a rejection record violates its contract."""


def _inbox_directory_signature(
    value: os.stat_result,
) -> tuple[int, int, int, int, int, int, int]:
    """Capture identity and entry-set change metadata for one inbox directory."""
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _verify_inbox_root_chain(
    root_chain: tuple[int, ...],
    root_components: tuple[str, ...],
    root_chain_identities: tuple[tuple[int, int], ...],
) -> os.stat_result:
    """Verify every path component still names the directory opened beneath its parent FD."""
    if (
        len(root_chain) != len(root_components) + 1
        or len(root_chain_identities) != len(root_components)
    ):
        raise InboxPlanError("inbox root path changed or is unsafe")

    named_root: os.stat_result | None = None
    for index, name in enumerate(root_components):
        try:
            opened = os.fstat(root_chain[index + 1])
            named = os.stat(
                name,
                dir_fd=root_chain[index],
                follow_symlinks=False,
            )
        except OSError:
            raise InboxPlanError("inbox root path changed or is unsafe") from None
        expected_identity = root_chain_identities[index]
        if (
            not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(named.st_mode)
            or stat.S_ISLNK(named.st_mode)
            or (opened.st_dev, opened.st_ino) != expected_identity
            or (named.st_dev, named.st_ino) != expected_identity
        ):
            raise InboxPlanError("inbox root path changed or is unsafe")
        named_root = named

    if named_root is None:
        try:
            return os.fstat(root_chain[-1])
        except OSError:
            raise InboxPlanError("inbox root path changed or is unsafe") from None
    return named_root


def _open_inbox_root_chain(
    root: Path,
) -> tuple[int, tuple[int, ...], tuple[str, ...], tuple[tuple[int, int], ...]]:
    """Open an absolute inbox path one no-follow directory component at a time."""
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory_flags |= getattr(os, "O_NONBLOCK", 0)
    anchor = root.anchor or os.path.sep
    components = tuple(part for part in root.parts if part != root.anchor)
    descriptors: list[int] = []
    identities: list[tuple[int, int]] = []

    try:
        try:
            descriptors.append(os.open(anchor, directory_flags))
        except OSError:
            raise InboxPlanError("inbox root is missing or unsafe") from None

        for name in components:
            try:
                child_descriptor = os.open(
                    name,
                    directory_flags,
                    dir_fd=descriptors[-1],
                )
            except OSError:
                raise InboxPlanError("inbox root changed or is unavailable") from None
            descriptors.append(child_descriptor)
            try:
                opened = os.fstat(child_descriptor)
                named = os.stat(
                    name,
                    dir_fd=descriptors[-2],
                    follow_symlinks=False,
                )
            except OSError:
                raise InboxPlanError("inbox root changed or is unavailable") from None
            identity = (opened.st_dev, opened.st_ino)
            if (
                not stat.S_ISDIR(opened.st_mode)
                or not stat.S_ISDIR(named.st_mode)
                or stat.S_ISLNK(named.st_mode)
                or (named.st_dev, named.st_ino) != identity
            ):
                raise InboxPlanError("inbox root changed or is unavailable")
            identities.append(identity)

        chain = tuple(descriptors)
        component_tuple = tuple(components)
        identity_tuple = tuple(identities)
        _verify_inbox_root_chain(chain, component_tuple, identity_tuple)
        return descriptors[-1], chain, component_tuple, identity_tuple
    except Exception:
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass
        raise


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


def _iter_inbox_tree_entries(root_descriptor: int) -> Any:
    """Yield the bounded inbox inventory through descriptors anchored at root."""
    allowed_directories = {"requests", "payloads", "rejections"}
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory_flags |= getattr(os, "O_NONBLOCK", 0)

    with os.scandir(root_descriptor) as root_entries:
        for entry in root_entries:
            name = entry.name
            metadata = os.stat(
                name,
                dir_fd=root_descriptor,
                follow_symlinks=False,
            )
            yield name, metadata
            if not stat.S_ISDIR(metadata.st_mode) or name not in allowed_directories:
                continue

            try:
                child_descriptor = os.open(
                    name,
                    directory_flags,
                    dir_fd=root_descriptor,
                )
            except OSError:
                raise InboxPlanError(
                    "inbox directory changed or is unsafe during tree enumeration"
                ) from None
            try:
                opened_child = os.fstat(child_descriptor)
                named_child = os.stat(
                    name,
                    dir_fd=root_descriptor,
                    follow_symlinks=False,
                )
                identity = (metadata.st_dev, metadata.st_ino)
                if (
                    not stat.S_ISDIR(opened_child.st_mode)
                    or (opened_child.st_dev, opened_child.st_ino) != identity
                    or not stat.S_ISDIR(named_child.st_mode)
                    or stat.S_ISLNK(named_child.st_mode)
                    or (named_child.st_dev, named_child.st_ino) != identity
                ):
                    raise InboxPlanError(
                        "inbox directory changed or is unsafe during tree enumeration"
                    )

                with os.scandir(child_descriptor) as child_entries:
                    for child in child_entries:
                        child_metadata = os.stat(
                            child.name,
                            dir_fd=child_descriptor,
                            follow_symlinks=False,
                        )
                        relative = f"{name}/{child.name}"
                        yield relative, child_metadata
                        if stat.S_ISDIR(child_metadata.st_mode):
                            raise InboxPlanError(
                                "inbox tree exceeds the configured directory-depth limit of 2"
                            )
            finally:
                os.close(child_descriptor)


def _read_bounded_rejection_text(
    relative_path: str,
    expected_root_identity: tuple[int, int],
    expected_rejections_identity: tuple[int, int],
    expected_file_signature: tuple[int, int, int, int, int, int, int],
    root_descriptor: int,
    root_chain: tuple[int, ...],
    root_components: tuple[str, ...],
    root_chain_identities: tuple[tuple[int, int], ...],
) -> str:
    """Read one rejection record beneath a pinned inbox-root directory."""
    def metadata_signature(value: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
        return (
            value.st_dev,
            value.st_ino,
            value.st_mode,
            value.st_nlink,
            value.st_size,
            value.st_mtime_ns,
            value.st_ctime_ns,
        )

    match = _REJECTION_RE.fullmatch(relative_path)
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

    try:
        opened_root = os.fstat(root_descriptor)
        named_root = _verify_inbox_root_chain(
            root_chain,
            root_components,
            root_chain_identities,
        )
    except OSError:
        raise InboxPlanError(
            "inbox root changed or is unavailable during rejection read"
        ) from None
    if (
        not stat.S_ISDIR(opened_root.st_mode)
        or (opened_root.st_dev, opened_root.st_ino) != expected_root_identity
        or stat.S_ISLNK(named_root.st_mode)
        or not stat.S_ISDIR(named_root.st_mode)
        or (named_root.st_dev, named_root.st_ino) != expected_root_identity
    ):
        raise InboxPlanError(
            "inbox root changed or is unavailable during rejection read"
        )

    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory_flags |= getattr(os, "O_NONBLOCK", 0)
    file_flags = os.O_RDONLY | os.O_NOFOLLOW
    file_flags |= getattr(os, "O_NONBLOCK", 0)
    parent_descriptor: int | None = None
    descriptor: int | None = None
    file_name = match.group(1) + ".json"
    try:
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
        if (
            not stat.S_ISDIR(opened_parent.st_mode)
            or (opened_parent.st_dev, opened_parent.st_ino)
            != expected_rejections_identity
        ):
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
            != expected_rejections_identity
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
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise InboxPlanError("rejection record must be a single-link regular file")
        if (
            opened.st_dev,
            opened.st_ino,
            opened.st_mode,
        ) != expected_file_signature[:3]:
            raise InboxPlanError("rejection record changed during bounded read")

        # Do not rely on fstat().st_size for admission or the read bound. The
        # descriptor metadata is checked for identity/link/timestamp stability,
        # while the named entry supplies the inventory signature and the bytes
        # actually read enforce the hard size ceiling.
        def stable_metadata_signature(
            value: os.stat_result,
        ) -> tuple[int, int, int, int, int, int]:
            return (
                value.st_dev,
                value.st_ino,
                value.st_mode,
                value.st_nlink,
                value.st_mtime_ns,
                value.st_ctime_ns,
            )

        try:
            named = os.stat(
                file_name,
                dir_fd=parent_descriptor,
                follow_symlinks=False,
            )
        except OSError:
            raise InboxPlanError("rejection record changed during bounded read") from None
        if (
            stat.S_ISLNK(named.st_mode)
            or not stat.S_ISREG(named.st_mode)
            or named.st_nlink != 1
        ):
            raise InboxPlanError("rejection record must be a single-link regular file")
        if (
            metadata_signature(named) != expected_file_signature
            or stable_metadata_signature(named) != stable_metadata_signature(opened)
        ):
            raise InboxPlanError("rejection record changed during bounded read")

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
            opened_root_after = os.fstat(root_descriptor)
            root_named_after = _verify_inbox_root_chain(
                root_chain,
                root_components,
                root_chain_identities,
            )
        except OSError:
            raise InboxPlanError(
                "rejection record or inbox root changed during bounded read"
            ) from None
        if (
            not stat.S_ISREG(opened_after.st_mode)
            or stat.S_ISLNK(opened_after.st_mode)
            or opened_after.st_nlink != 1
            or stat.S_ISLNK(named_after.st_mode)
            or not stat.S_ISREG(named_after.st_mode)
            or named_after.st_nlink != 1
            or metadata_signature(named_after) != expected_file_signature
            or stable_metadata_signature(opened_after) != stable_metadata_signature(opened)
            or stable_metadata_signature(named_after) != stable_metadata_signature(opened_after)
            or len(raw) != named_after.st_size
        ):
            raise InboxPlanError("rejection record changed during bounded read")
        if (
            not stat.S_ISDIR(parent_named_after.st_mode)
            or stat.S_ISLNK(parent_named_after.st_mode)
            or (parent_named_after.st_dev, parent_named_after.st_ino)
            != expected_rejections_identity
            or not stat.S_ISDIR(opened_root_after.st_mode)
            or (opened_root_after.st_dev, opened_root_after.st_ino)
            != expected_root_identity
            or stat.S_ISLNK(root_named_after.st_mode)
            or not stat.S_ISDIR(root_named_after.st_mode)
            or (root_named_after.st_dev, root_named_after.st_ino)
            != expected_root_identity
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


def _load_rejection(
    relative_path: str,
    expected_id: str,
    expected_root_identity: tuple[int, int],
    expected_rejections_identity: tuple[int, int],
    expected_file_signature: tuple[int, int, int, int, int, int, int],
    root_descriptor: int,
    root_chain: tuple[int, ...],
    root_components: tuple[str, ...],
    root_chain_identities: tuple[tuple[int, int], ...],
) -> dict[str, Any]:
    try:
        raw = _read_bounded_rejection_text(
            relative_path,
            expected_root_identity,
            expected_rejections_identity,
            expected_file_signature,
            root_descriptor,
            root_chain,
            root_components,
            root_chain_identities,
        )
        value = json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_non_finite_constant,
            parse_float=_parse_finite_float,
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
    if (
        not _OS_OPEN_SUPPORTS_DIR_FD
        or not _OS_STAT_SUPPORTS_DIR_FD
        or not _OS_SCANDIR_SUPPORTS_FD
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
    ):
        raise InboxPlanError("safe descriptor-relative inbox traversal is unavailable")

    root_descriptor, root_chain, root_components, root_chain_identities = (
        _open_inbox_root_chain(root)
    )
    try:
        opened_root = os.fstat(root_descriptor)
        named_root = _verify_inbox_root_chain(
            root_chain,
            root_components,
            root_chain_identities,
        )
        expected_root_identity = (opened_root.st_dev, opened_root.st_ino)
        expected_root_signature = _inbox_directory_signature(opened_root)
        if (
            not stat.S_ISDIR(opened_root.st_mode)
            or _inbox_directory_signature(named_root) != expected_root_signature
        ):
            raise InboxPlanError("inbox root changed or is unavailable")
        return _build_inbox_plan_from_root(
            root_descriptor,
            expected_root_identity,
            expected_root_signature,
            root_chain,
            root_components,
            root_chain_identities,
        )
    finally:
        for descriptor in reversed(root_chain):
            os.close(descriptor)


def _build_inbox_plan_from_root(
    root_descriptor: int,
    expected_root_identity: tuple[int, int],
    expected_root_signature: tuple[int, int, int, int, int, int, int],
    root_chain: tuple[int, ...],
    root_components: tuple[str, ...],
    root_chain_identities: tuple[tuple[int, int], ...],
) -> InboxPlan:
    requests: dict[str, str] = {}
    rejection_paths: dict[str, str] = {}
    allowed_directories = {"requests", "payloads", "rejections"}
    directory_identities: dict[str, tuple[int, int]] = {}
    directory_signatures: dict[str, tuple[int, int, int, int, int, int, int]] = {}
    file_identities: dict[str, tuple[int, int, int, int, int, int, int]] = {}
    tree_entries: list[tuple[str, os.stat_result]] = []
    try:
        tree_iterator = iter(_iter_inbox_tree_entries(root_descriptor))
        while True:
            try:
                relative, metadata = next(tree_iterator)
            except StopIteration:
                break
            if len(relative.split("/")) > 2:
                raise InboxPlanError(
                    "inbox tree exceeds the configured directory-depth limit of 2"
                )
            if len(tree_entries) >= _MAX_INBOX_TREE_ENTRIES:
                raise InboxPlanError(
                    "inbox tree entry count exceeds the bounded per-run limit of "
                    f"{_MAX_INBOX_TREE_ENTRIES}"
                )
            tree_entries.append((relative, metadata))
    except InboxPlanError:
        raise
    except OSError:
        raise InboxPlanError("inbox tree could not be enumerated safely") from None

    # Metadata was captured relative to pinned root/child FDs. Sorting detached
    # names gives deterministic validation without resolving replaceable paths.
    for relative, metadata in sorted(tree_entries, key=lambda item: item[0]):
        if stat.S_ISLNK(metadata.st_mode):
            raise InboxPlanError("inbox tree contains a symlink")
        if stat.S_ISDIR(metadata.st_mode):
            if relative not in allowed_directories:
                raise InboxPlanError("inbox tree contains an unexpected directory")
            directory_identities[relative] = (metadata.st_dev, metadata.st_ino)
            directory_signatures[relative] = _inbox_directory_signature(metadata)
            continue
        if not stat.S_ISREG(metadata.st_mode):
            raise InboxPlanError("inbox tree contains a non-regular entry")
        if metadata.st_nlink != 1:
            raise InboxPlanError("inbox tree contains a hard-linked file")
        file_identities[relative] = (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_mode,
            metadata.st_nlink,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
        )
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
            rejection_paths[request_id] = relative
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
            expected_root_identity,
            directory_identities.get("rejections", (0, 0)),
            file_identities[path],
            root_descriptor,
            root_chain,
            root_components,
            root_chain_identities,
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
        opened_root_before_return = os.fstat(root_descriptor)
        root_before_return = _verify_inbox_root_chain(
            root_chain,
            root_components,
            root_chain_identities,
        )
    except OSError:
        raise InboxPlanError("inbox root changed during plan construction") from None
    if (
        not stat.S_ISDIR(opened_root_before_return.st_mode)
        or _inbox_directory_signature(opened_root_before_return)
        != expected_root_signature
        or stat.S_ISLNK(root_before_return.st_mode)
        or not stat.S_ISDIR(root_before_return.st_mode)
        or _inbox_directory_signature(root_before_return) != expected_root_signature
    ):
        raise InboxPlanError("inbox root changed during plan construction")
    directory_descriptors: dict[str, int] = {}
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory_flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        for directory_name, expected_identity in directory_identities.items():
            directory_descriptor = -1
            try:
                directory_descriptor = os.open(
                    directory_name,
                    directory_flags,
                    dir_fd=root_descriptor,
                )
                opened_directory = os.fstat(directory_descriptor)
                named_directory = os.stat(
                    directory_name,
                    dir_fd=root_descriptor,
                    follow_symlinks=False,
                )
            except OSError:
                if directory_descriptor >= 0:
                    os.close(directory_descriptor)
                raise InboxPlanError(
                    "inbox directory changed during plan construction"
                ) from None
            if (
                not stat.S_ISDIR(opened_directory.st_mode)
                or (opened_directory.st_dev, opened_directory.st_ino) != expected_identity
                or stat.S_ISLNK(named_directory.st_mode)
                or not stat.S_ISDIR(named_directory.st_mode)
                or (named_directory.st_dev, named_directory.st_ino) != expected_identity
                or _inbox_directory_signature(opened_directory)
                != directory_signatures[directory_name]
                or _inbox_directory_signature(named_directory)
                != directory_signatures[directory_name]
            ):
                os.close(directory_descriptor)
                raise InboxPlanError("inbox directory changed during plan construction")
            directory_descriptors[directory_name] = directory_descriptor

        for relative_path, expected_signature in file_identities.items():
            if "/" in relative_path:
                parent_name, file_name = relative_path.split("/", 1)
                parent_descriptor = directory_descriptors.get(parent_name)
                if parent_descriptor is None or "/" in file_name:
                    raise InboxPlanError(
                        "inbox file path is outside the validated layout"
                    )
            else:
                file_name = relative_path
                parent_descriptor = root_descriptor
            try:
                current_file = os.stat(
                    file_name,
                    dir_fd=parent_descriptor,
                    follow_symlinks=False,
                )
            except OSError:
                raise InboxPlanError(
                    "inbox file changed during plan construction"
                ) from None
            current_signature = (
                current_file.st_dev,
                current_file.st_ino,
                current_file.st_mode,
                current_file.st_nlink,
                current_file.st_size,
                current_file.st_mtime_ns,
                current_file.st_ctime_ns,
            )
            if (
                stat.S_ISLNK(current_file.st_mode)
                or not stat.S_ISREG(current_file.st_mode)
                or current_signature != expected_signature
            ):
                raise InboxPlanError("inbox file changed during plan construction")

        # Revalidate entry-set signatures after every rejection/file read.
        # A first-pass check of an early child can become stale while a later
        # sibling is being checked. Repeat the bounded three-directory sweep,
        # then check the root last so additions to any previously checked
        # namespace are detected before the plan is returned.
        def verify_root_signature() -> None:
            try:
                opened_root_now = os.fstat(root_descriptor)
                named_root_now = _verify_inbox_root_chain(
                    root_chain,
                    root_components,
                    root_chain_identities,
                )
            except OSError:
                raise InboxPlanError(
                    "inbox root changed during plan construction"
                ) from None
            if (
                not stat.S_ISDIR(opened_root_now.st_mode)
                or _inbox_directory_signature(opened_root_now) != expected_root_signature
                or stat.S_ISLNK(named_root_now.st_mode)
                or not stat.S_ISDIR(named_root_now.st_mode)
                or _inbox_directory_signature(named_root_now) != expected_root_signature
            ):
                raise InboxPlanError("inbox root changed during plan construction")

        def verify_child_directory_signatures() -> None:
            for directory_name, expected_identity in directory_identities.items():
                directory_descriptor = directory_descriptors[directory_name]
                try:
                    opened_directory_now = os.fstat(directory_descriptor)
                    named_directory_now = os.stat(
                        directory_name,
                        dir_fd=root_descriptor,
                        follow_symlinks=False,
                    )
                except OSError:
                    raise InboxPlanError(
                        "inbox directory changed during plan construction"
                    ) from None
                if (
                    not stat.S_ISDIR(opened_directory_now.st_mode)
                    or (opened_directory_now.st_dev, opened_directory_now.st_ino)
                    != expected_identity
                    or _inbox_directory_signature(opened_directory_now)
                    != directory_signatures[directory_name]
                    or stat.S_ISLNK(named_directory_now.st_mode)
                    or not stat.S_ISDIR(named_directory_now.st_mode)
                    or (named_directory_now.st_dev, named_directory_now.st_ino)
                    != expected_identity
                    or _inbox_directory_signature(named_directory_now)
                    != directory_signatures[directory_name]
                ):
                    raise InboxPlanError(
                        "inbox directory changed during plan construction"
                    )

        verify_child_directory_signatures()
        verify_root_signature()
        verify_child_directory_signatures()
        verify_root_signature()
    finally:
        for directory_descriptor in directory_descriptors.values():
            os.close(directory_descriptor)
    return InboxPlan(
        pending_requests=pending,
        rejected_request_ids=tuple(sorted(rejections)),
    )
