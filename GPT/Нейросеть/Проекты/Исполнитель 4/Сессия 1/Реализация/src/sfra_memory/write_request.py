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
_MAX_SENSITIVE_SCAN_DEPTH = 64
_MAX_SENSITIVE_SCAN_ITEMS = 100_000
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PAYLOAD_PATH_RE = re.compile(r"^payloads/[0-9a-f]{64}\.bin$")
_OS_OPEN_SUPPORTS_DIR_FD = os.open in getattr(os, "supports_dir_fd", set())
_OS_STAT_SUPPORTS_DIR_FD = os.stat in getattr(os, "supports_dir_fd", set())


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


def _read_regular_file(path: Path, root: Path, *, max_bytes: int) -> bytes:
    """Read one bounded inbox file through pinned, no-follow directory descriptors.

    Every path component is opened relative to its already-open parent. This is
    deliberately stricter than checking Path.is_symlink() and then opening an
    absolute path: O_NOFOLLOW protects only the final component of an absolute
    open, not replaceable intermediate directories.
    """
    if (
        not _OS_OPEN_SUPPORTS_DIR_FD
        or not _OS_STAT_SUPPORTS_DIR_FD
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
    ):
        raise MemoryWriteRequestError(
            "safe descriptor-relative inbox reads are unavailable on this platform"
        )
    if type(max_bytes) is not int or max_bytes < 1:
        raise MemoryWriteRequestError("inbox input size limit is invalid")

    root_abs = root.absolute()
    candidate = path if path.is_absolute() else Path.cwd() / path
    candidate_abs = candidate.absolute()
    try:
        relative = candidate_abs.relative_to(root_abs)
    except ValueError:
        raise MemoryWriteRequestError("inbox input is outside the configured root") from None
    if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
        raise MemoryWriteRequestError("inbox input is not a regular file")
    if root_abs.anchor != os.path.sep:
        raise MemoryWriteRequestError(
            "safe descriptor-relative inbox reads are unavailable for this path anchor"
        )

    root_parts = root_abs.parts[1:]
    relative_parts = relative.parts
    directory_parts = (*root_parts, *relative_parts[:-1])
    file_name = relative_parts[-1]
    directory_flags = (
        os.O_RDONLY
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    file_flags = (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )

    directory_descriptors: list[int] = []
    verification_descriptors: list[int] = []
    file_descriptor: int | None = None

    def open_directory_chain(
        components: tuple[str, ...],
        *,
        failure_message: str,
    ) -> tuple[list[int], list[tuple[int, int]]]:
        descriptors: list[int] = []
        identities: list[tuple[int, int]] = []
        try:
            try:
                current = os.open(os.path.sep, directory_flags)
            except OSError:
                raise MemoryWriteRequestError(failure_message) from None
            descriptors.append(current)
            for component in components:
                try:
                    child = os.open(
                        component,
                        directory_flags,
                        dir_fd=current,
                    )
                except OSError:
                    raise MemoryWriteRequestError(failure_message) from None
                descriptors.append(child)
                try:
                    opened = os.fstat(child)
                    named = os.stat(
                        component,
                        dir_fd=current,
                        follow_symlinks=False,
                    )
                except OSError:
                    raise MemoryWriteRequestError(failure_message) from None
                if (
                    not stat.S_ISDIR(opened.st_mode)
                    or stat.S_ISLNK(named.st_mode)
                    or not stat.S_ISDIR(named.st_mode)
                    or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
                ):
                    raise MemoryWriteRequestError(failure_message)
                identities.append((opened.st_dev, opened.st_ino))
                current = child
            return descriptors, identities
        except Exception:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
            raise

    try:
        # Open the configured root and the relative parent chain from "/".
        directory_descriptors, directory_identities = open_directory_chain(
            directory_parts,
            failure_message="inbox input must not traverse symlinks or replaced directories",
        )
        parent_descriptor = directory_descriptors[-1]
        root_component_count = len(root_parts)
        root_descriptor = directory_descriptors[root_component_count]
        root_metadata = os.fstat(root_descriptor)
        expected_root_identity = (root_metadata.st_dev, root_metadata.st_ino)

        try:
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
        except OSError:
            raise MemoryWriteRequestError(
                "inbox input could not be opened safely"
            ) from None

        if (
            not stat.S_ISREG(before.st_mode)
            or stat.S_ISLNK(named_before.st_mode)
            or not stat.S_ISREG(named_before.st_mode)
            or before.st_nlink != 1
            or named_before.st_nlink != 1
            or (before.st_dev, before.st_ino) != (named_before.st_dev, named_before.st_ino)
        ):
            raise MemoryWriteRequestError("inbox input is not a stable regular file")
        if before.st_size <= 0 or before.st_size > max_bytes:
            raise MemoryWriteRequestError("inbox input size is outside the configured limit")

        chunks: list[bytes] = []
        total_bytes = 0
        while total_bytes <= max_bytes:
            requested = min(64 * 1024, max_bytes + 1 - total_bytes)
            try:
                chunk = os.read(file_descriptor, requested)
            except OSError:
                raise MemoryWriteRequestError(
                    "inbox input could not be read safely"
                ) from None
            if not chunk:
                break
            chunks.append(chunk)
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise MemoryWriteRequestError(
                    "inbox input size is outside the configured limit"
                )

        try:
            after = os.fstat(file_descriptor)
            named_after = os.stat(
                file_name,
                dir_fd=parent_descriptor,
                follow_symlinks=False,
            )
        except OSError:
            raise MemoryWriteRequestError(
                "inbox input changed while it was being read"
            ) from None

        def file_signature(value: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
            return (
                value.st_dev,
                value.st_ino,
                value.st_mode,
                value.st_nlink,
                value.st_size,
                value.st_mtime_ns,
                value.st_ctime_ns,
            )

        if (
            total_bytes <= 0
            or total_bytes != after.st_size
            or after.st_nlink != 1
            or named_after.st_nlink != 1
            or file_signature(after) != file_signature(before)
            or file_signature(named_after) != file_signature(before)
        ):
            raise MemoryWriteRequestError("inbox input changed while it was being read")

        # Re-open the whole directory chain from "/" after the read. This
        # detects a root/ancestor rename or replacement while the file FD was
        # held, rather than trusting only names relative to old parent FDs.
        verification_descriptors, verification_identities = open_directory_chain(
            directory_parts,
            failure_message="inbox input changed while it was being read",
        )
        if verification_identities != directory_identities:
            raise MemoryWriteRequestError("inbox input changed while it was being read")
        verified_parent = verification_descriptors[-1]
        verified_root = verification_descriptors[root_component_count]
        verified_root_metadata = os.fstat(verified_root)
        if (
            (verified_root_metadata.st_dev, verified_root_metadata.st_ino)
            != expected_root_identity
        ):
            raise MemoryWriteRequestError("inbox input changed while it was being read")
        try:
            verified_name = os.stat(
                file_name,
                dir_fd=verified_parent,
                follow_symlinks=False,
            )
        except OSError:
            raise MemoryWriteRequestError(
                "inbox input changed while it was being read"
            ) from None
        if (
            stat.S_ISLNK(verified_name.st_mode)
            or not stat.S_ISREG(verified_name.st_mode)
            or file_signature(verified_name) != file_signature(before)
        ):
            raise MemoryWriteRequestError("inbox input changed while it was being read")

        return b"".join(chunks)
    finally:
        if file_descriptor is not None:
            os.close(file_descriptor)
        for descriptor in reversed(verification_descriptors):
            os.close(descriptor)
        for descriptor in reversed(directory_descriptors):
            os.close(descriptor)


def _schema() -> dict[str, Any]:
    schema_path = Path(__file__).with_name("schemas") / "write-request-v1.schema.json"
    try:
        value = json.loads(schema_path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(value)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, SchemaError):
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
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise MemoryWriteRequestError(f"{label} is not valid UTF-8 JSON") from None
    except (RecursionError, ValueError):
        raise MemoryWriteRequestError(
            f"{label} exceeds the configured JSON decoding limits"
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
    except (ValidationError, RecursionError):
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
