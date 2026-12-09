"""Command line entry point for the isolated SFRA memory writer."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from .github_gitdata import GitDataError, GitHubGitDataPort
from .store import MemoryStore, MemoryStoreError
from .auditor import MemoryAuditError, MemoryAuditor
from .capture import (
    CaptureError,
    preview_computation_artifact,
    preview_computation_artifact_batch,
)
from .write_request import (
    MAX_PAYLOAD_BYTES,
    MAX_REQUEST_BYTES,
    MemoryWriteRequestError,
    _parse_json_object,
    _read_regular_file,
    process_write_request,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sfra-memory")
    commands = parser.add_subparsers(dest="command", required=True)
    consume = commands.add_parser("consume", help="validate and persist one inbox request")
    consume.add_argument("--request-file", required=True)
    consume.add_argument("--inbox-root", required=True)
    consume.add_argument("--repository", required=True)
    consume.add_argument("--authenticated-actor", required=True)

    audit = commands.add_parser("audit", help="verify one exact sfra-memory snapshot")
    audit.add_argument("--repository", required=True)
    audit.add_argument("--commit-sha")

    preview = commands.add_parser(
        "preview-artifact",
        help="offline metadata-only validation; does not write files or contact GitHub",
    )
    preview.add_argument("--input-root", required=True)
    preview.add_argument("--request-file", required=True, help="relative to --input-root")
    preview.add_argument("--payload-file", required=True, help="relative to --input-root")

    preview_batch = commands.add_parser(
        "preview-batch",
        help="offline metadata-only preview of a bounded artifact manifest",
    )
    preview_batch.add_argument("--input-root", required=True)
    preview_batch.add_argument("--manifest-file", required=True, help="relative to --input-root")
    return parser


def _preview_artifact(args: argparse.Namespace) -> int:
    root = Path(args.input_root).expanduser()
    request_path = Path(args.request_file)
    payload_path = Path(args.payload_file)
    if not request_path.is_absolute():
        request_path = root / request_path
    if not payload_path.is_absolute():
        payload_path = root / payload_path
    try:
        request_raw = _read_regular_file(request_path, root, max_bytes=MAX_REQUEST_BYTES)
        payload = _read_regular_file(payload_path, root, max_bytes=MAX_PAYLOAD_BYTES)
        request = _parse_json_object(request_raw, "write request")
        report = preview_computation_artifact(request, payload)
    except (CaptureError, MemoryWriteRequestError, OSError, ValueError):
        print("SFRA_MEMORY_CAPTURE_PREVIEW_FAILED", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _preview_batch(args: argparse.Namespace) -> int:
    root = Path(args.input_root).expanduser()
    manifest_path = Path(args.manifest_file)
    if not manifest_path.is_absolute():
        manifest_path = root / manifest_path
    try:
        manifest_raw = _read_regular_file(
            manifest_path, root, max_bytes=MAX_REQUEST_BYTES
        )
        manifest = _parse_json_object(manifest_raw, "capture preview manifest")
        if (
            set(manifest) != {"format", "schema_version", "artifacts"}
            or manifest.get("format") != "sfra.memory.capture-preview-manifest.v1"
            or manifest.get("schema_version") != 1
            or not isinstance(manifest.get("artifacts"), list)
            or not 1 <= len(manifest["artifacts"]) <= 100
        ):
            raise CaptureError("capture preview manifest does not match the v1 contract")

        artifacts = []
        for item in manifest["artifacts"]:
            if not isinstance(item, dict) or set(item) != {"request_file", "payload_file"}:
                raise CaptureError("capture preview manifest entry is malformed")
            for field in ("request_file", "payload_file"):
                value = item[field]
                if (
                    not isinstance(value, str)
                    or not value
                    or Path(value).is_absolute()
                    or any(part in {"", ".", ".."} for part in Path(value).parts)
                ):
                    raise CaptureError("capture preview manifest path is unsafe")
            request_raw = _read_regular_file(
                root / item["request_file"], root, max_bytes=MAX_REQUEST_BYTES
            )
            payload = _read_regular_file(
                root / item["payload_file"], root, max_bytes=MAX_PAYLOAD_BYTES
            )
            request = _parse_json_object(request_raw, "write request")
            artifacts.append((request, payload))
        report = preview_computation_artifact_batch(artifacts)
    except (CaptureError, MemoryWriteRequestError, OSError, ValueError):
        print("SFRA_MEMORY_CAPTURE_BATCH_PREVIEW_FAILED", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "preview-artifact":
        return _preview_artifact(args)
    if args.command == "preview-batch":
        return _preview_batch(args)
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("SFRA_MEMORY_CONFIGURATION_ERROR", file=sys.stderr)
        return 2
    if args.repository != "yeatu/obsidianGP":
        print("SFRA_MEMORY_REPOSITORY_REJECTED", file=sys.stderr)
        return 2

    if args.command == "audit":
        try:
            port = GitHubGitDataPort(args.repository, token)
            report = MemoryAuditor(port).audit(args.commit_sha)
        except (MemoryAuditError, GitDataError, OSError, ValueError) as exc:
            if isinstance(exc, (MemoryAuditError, GitDataError, ValueError)):
                detail = str(exc)
            else:
                detail = "operating-system error"
            print(f"SFRA_MEMORY_AUDIT_FAILED [{type(exc).__name__}]: {detail}", file=sys.stderr)
            return 1
        print(json.dumps(report, sort_keys=True))
        return 0

    try:
        port = GitHubGitDataPort(args.repository, token)
        store = MemoryStore(port)
        result = process_write_request(
            args.request_file,
            inbox_root=args.inbox_root,
            store=store,
            authenticated_actor=args.authenticated_actor,
        )
    except (MemoryWriteRequestError, MemoryStoreError, GitDataError, OSError, ValueError):
        print("SFRA_MEMORY_WRITE_FAILED", file=sys.stderr)
        return 1

    print(json.dumps({
        "status": "STORED",
        "branch": result.branch,
        "commit_sha": result.commit_sha,
        "record_id": result.logical_id,
        "object_sha256": result.object_sha256,
        "event_id": result.event_id,
        "sequence": result.sequence,
        "idempotent_replay": result.idempotent_replay,
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
