"""Owner-gated GitHub inbox consumer for durable SFRA memory."""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from typing import Any, Mapping

from jsonschema import Draft202012Validator, ValidationError

from .github_gitdata import BranchConflict, GitDataError, GitHubGitDataPort
from .store import IdempotencyConflict, MemorySchemaError, MemoryStore, MemoryStoreError

REPOSITORY = "yeatu/obsidianGP"
INBOX_BRANCH = "sfra-memory-inbox"
REQUEST_PREFIX = "memory-inbox/v1/requests/"
MEMORY_BRANCH = "sfra-memory"
MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_REQUESTS_PER_PUSH = 50
MAX_ARTIFACT_BYTES = 20 * 1024 * 1024
_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REQUEST_PATH = re.compile(
    r"^memory-inbox/v1/requests/([A-Za-z0-9][A-Za-z0-9._-]{0,127})\.json$"
)
_FORBIDDEN_KEY = re.compile(
    r"(?:password|passwd|secret|client[_-]?secret|api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|private[_-]?key|credential|authorization)",
    re.IGNORECASE,
)
_SECRET_TEXT = re.compile(
    r"-----BEGIN (?:OPENSSH |RSA |EC |ENCRYPTED )?PRIVATE KEY-----|"
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b|"
    r"\bAKIA[0-9A-Z]{16}\b"
)

REQUEST_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["format", "schema_version", "request_id", "record_kind", "record"],
    "properties": {
        "format": {"const": "sfra.memory.write-request.v1"},
        "schema_version": {"const": 1},
        "request_id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"},
        "record_kind": {
            "enum": [
                "knowledge_record",
                "interaction_record",
                "computation_artifact",
                "facet_assignment",
            ]
        },
        "record": {"type": "object"},
        "payload_base64": {"type": "string", "minLength": 4},
    },
}


class WriterRequestError(ValueError):
    """A request envelope is invalid or outside the writer contract."""


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise WriterRequestError("request contains duplicate JSON object keys")
        result[key] = value
    return result


def _scan_for_secrets(value: Any) -> None:
    """Reject credential-bearing fields and high-confidence secret material."""
    if isinstance(value, Mapping):
        for key, child in value.items():
            if isinstance(key, str) and _FORBIDDEN_KEY.search(key):
                raise WriterRequestError("request contains a credential-like field")
            _scan_for_secrets(child)
    elif isinstance(value, list):
        for child in value:
            _scan_for_secrets(child)
    elif isinstance(value, str) and _SECRET_TEXT.search(value):
        raise WriterRequestError("request contains high-confidence credential material")


def validate_request(value: Any, *, expected_request_id: str) -> dict[str, Any]:
    """Validate an envelope without exposing its body in an error message."""
    if not isinstance(value, dict):
        raise WriterRequestError("request envelope must be a JSON object")
    try:
        Draft202012Validator(REQUEST_SCHEMA).validate(value)
    except ValidationError:
        raise WriterRequestError("request envelope failed schema validation") from None
    request_id = value["request_id"]
    if not _REQUEST_ID.fullmatch(request_id) or request_id != expected_request_id:
        raise WriterRequestError("request ID does not match its immutable inbox filename")
    kind = value["record_kind"]
    has_payload = "payload_base64" in value
    if kind == "computation_artifact" and not has_payload:
        raise WriterRequestError("computation artifact request requires payload_base64")
    if kind != "computation_artifact" and has_payload:
        raise WriterRequestError("payload_base64 is only supported for computation artifacts")
    record = value["record"]
    if not isinstance(record, dict):
        raise WriterRequestError("record must be a JSON object")
    _scan_for_secrets(record)
    if kind == "computation_artifact":
        encoded = value["payload_base64"]
        max_encoded = 4 * ((MAX_ARTIFACT_BYTES + 2) // 3)
        if len(encoded) > max_encoded:
            raise WriterRequestError("encoded artifact exceeds the configured size limit")
        try:
            payload = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise WriterRequestError("payload_base64 is invalid") from None
        if not payload or len(payload) > MAX_ARTIFACT_BYTES:
            raise WriterRequestError("artifact payload is empty or exceeds the configured size limit")
        media = record.get("payload")
        if not isinstance(media, dict) or not isinstance(media.get("media_type"), str) or not media["media_type"]:
            raise WriterRequestError("artifact record must declare payload.media_type")
    return value


def parse_changed_paths(raw: bytes) -> list[str]:
    """Parse NUL-delimited Git paths and keep only exact request-envelope paths."""
    if not isinstance(raw, bytes):
        raise TypeError("changed path list must be bytes")
    if raw and not raw.endswith(b"\x00"):
        raise WriterRequestError("Git changed-path list is not NUL terminated")
    paths: list[str] = []
    seen: set[str] = set()
    for part in raw.split(b"\x00"):
        if not part:
            continue
        try:
            path = part.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise WriterRequestError("inbox contains a non-UTF-8 path") from None
        match = _REQUEST_PATH.fullmatch(path)
        if not match:
            raise WriterRequestError("push changed a path outside the memory request inbox")
        if path not in seen:
            seen.add(path)
            paths.append(path)
    if not paths:
        raise WriterRequestError("push contains no new memory request envelopes")
    if len(paths) > MAX_REQUESTS_PER_PUSH:
        raise WriterRequestError("push exceeds the bounded request batch size")
    return sorted(paths)


def _read_request_file(inbox_root: Path, relative_path: str) -> dict[str, Any]:
    match = _REQUEST_PATH.fullmatch(relative_path)
    if not match:
        raise WriterRequestError("request path is outside the fixed inbox root")
    expected_id = match.group(1)
    root = inbox_root.resolve(strict=True)
    path = root.joinpath(*PurePosixPath(relative_path).parts)
    for candidate in (
        root,
        root / "memory-inbox",
        root / "memory-inbox" / "v1",
        root / "memory-inbox" / "v1" / "requests",
        path,
    ):
        if candidate.is_symlink():
            raise WriterRequestError("inbox request paths must not contain symlinks")
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
        info = resolved.stat()
    except (OSError, ValueError):
        raise WriterRequestError("request file is missing or outside the inbox checkout") from None
    if not path.is_file() or info.st_size < 1 or info.st_size > MAX_REQUEST_BYTES:
        raise WriterRequestError("request file is empty, non-regular or exceeds its size limit")
    raw = resolved.read_bytes()
    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_reject_duplicate_pairs,
        )
    except WriterRequestError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise WriterRequestError("request file is not valid UTF-8 JSON") from None
    return validate_request(value, expected_request_id=expected_id)


def _assert_exact_inbox_checkout(inbox_root: Path, expected_sha: str) -> None:
    try:
        observed = subprocess.run(
            ["git", "-C", str(inbox_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise WriterRequestError("cannot verify exact inbox checkout") from None
    if observed != expected_sha or not re.fullmatch(r"[0-9a-f]{40}", expected_sha):
        raise WriterRequestError("inbox checkout does not match the exact push commit")
    try:
        raw = subprocess.run(
            ["git", "-C", str(inbox_root), "ls-tree", "-r", "-z", "--full-tree", expected_sha],
            check=True,
            capture_output=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise WriterRequestError("cannot verify inbox branch tree") from None
    entries = [item for item in raw.split(b"\x00") if item]
    for entry in entries:
        try:
            metadata, path_bytes = entry.split(b"\t", 1)
            mode, object_type, _sha = metadata.decode("ascii").split(" ", 2)
            path = path_bytes.decode("utf-8", errors="strict")
        except (ValueError, UnicodeDecodeError):
            raise WriterRequestError("inbox tree contains an invalid Git entry") from None
        allowed = (
            path == "README.md"
            or path == "memory-inbox/v1/README.md"
            or _REQUEST_PATH.fullmatch(path) is not None
        )
        if not allowed or mode != "100644" or object_type != "blob":
            raise WriterRequestError("inbox branch contains a file outside the request-only tree contract")


def process_request(store: MemoryStore, request: Mapping[str, Any]):
    """Route one validated envelope into the append-only memory store."""
    request_id = request["request_id"]
    record = request["record"]
    kind = request["record_kind"]
    created_at = record.get("created_at")
    if not isinstance(created_at, str):
        raise WriterRequestError("record.created_at is required")
    common = {
        "event_id": request_id,
        "actor_type": "system",
        "actor_id": "sfra-memory-writer",
        "created_at": created_at,
    }
    if kind == "interaction_record":
        return store.append_interaction_record(record, **common)
    if kind == "computation_artifact":
        try:
            payload = base64.b64decode(request["payload_base64"], validate=True)
        except (binascii.Error, ValueError):
            raise WriterRequestError("payload_base64 is invalid") from None
        return store.append_artifact_payload(record, payload, **common)
    if kind == "facet_assignment":
        target = record.get("target")
        target_type = target.get("target_type") if isinstance(target, dict) else None
        if not isinstance(target_type, str):
            raise WriterRequestError("facet assignment target type is required")
        return store.append_record(
            record,
            record_kind=kind,
            target_type=target_type,
            **common,
        )
    target_type = record.get("record_kind")
    if not isinstance(target_type, str) or not target_type:
        raise WriterRequestError("knowledge record kind is required")
    return store.append_record(
        record,
        record_kind=kind,
        target_type=target_type,
        **common,
    )


def process_inbox(
    *,
    inbox_root: Path,
    changed_paths: list[str],
    expected_inbox_sha: str,
    repository: str,
    token: str,
) -> list[dict[str, Any]]:
    """Process exact changed requests, committing each independently and idempotently."""
    _assert_exact_inbox_checkout(inbox_root, expected_inbox_sha)
    port = GitHubGitDataPort(repository, token)
    store = MemoryStore(port)
    results: list[dict[str, Any]] = []
    for relative_path in changed_paths:
        request = _read_request_file(inbox_root, relative_path)
        result = process_request(store, request)
        results.append({
            "request_id": request["request_id"],
            "object_sha256": result.object_sha256,
            "commit_sha": result.commit_sha,
            "idempotent_replay": result.idempotent_replay,
        })
    return results


def _safe_failure_code(exc: Exception) -> str:
    if isinstance(exc, IdempotencyConflict):
        return "IDEMPOTENCY_CONFLICT"
    if isinstance(exc, MemorySchemaError):
        return "SCHEMA_REJECTED"
    if isinstance(exc, (WriterRequestError, ValueError)):
        return "REQUEST_REJECTED"
    if isinstance(exc, BranchConflict):
        return "BRANCH_CONFLICT"
    if isinstance(exc, (GitDataError, MemoryStoreError)):
        return "MEMORY_STORE_ERROR"
    return "UNEXPECTED_RUNTIME_ERROR"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Process owner-approved SFRA memory inbox requests.")
    parser.add_argument("--inbox-root", type=Path, required=True)
    parser.add_argument("--changed-files", type=Path, required=True)
    args = parser.parse_args(argv)

    repository = os.environ.get("GITHUB_REPOSITORY", "")
    actor = os.environ.get("GITHUB_ACTOR", "")
    ref = os.environ.get("GITHUB_REF", "")
    enabled = os.environ.get("SFRA_MEMORY_WRITER_ENABLED", "")
    expected_sha = os.environ.get("GITHUB_EVENT_AFTER", "")
    token = os.environ.get("GITHUB_TOKEN", "")

    if repository != REPOSITORY or actor != "yeatu" or ref != f"refs/heads/{INBOX_BRANCH}" or enabled != "1":
        print("SFRA_MEMORY_WRITER=REJECTED code=ADMISSION_GUARD", file=sys.stderr)
        return 2
    if not token or not re.fullmatch(r"[0-9a-f]{40}", expected_sha):
        print("SFRA_MEMORY_WRITER=REJECTED code=RUNTIME_CONFIGURATION", file=sys.stderr)
        return 2

    try:
        changed = parse_changed_paths(args.changed_files.read_bytes())
        results = process_inbox(
            inbox_root=args.inbox_root,
            changed_paths=changed,
            expected_inbox_sha=expected_sha,
            repository=repository,
            token=token,
        )
    except Exception as exc:
        print(f"SFRA_MEMORY_WRITER=FAILED code={_safe_failure_code(exc)}", file=sys.stderr)
        return 1

    for item in results:
        print(
            "SFRA_MEMORY_WRITER=COMMITTED "
            f"request_id={item['request_id']} "
            f"object_sha256={item['object_sha256']} "
            f"commit_sha={item['commit_sha']} "
            f"idempotent_replay={str(item['idempotent_replay']).lower()}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
