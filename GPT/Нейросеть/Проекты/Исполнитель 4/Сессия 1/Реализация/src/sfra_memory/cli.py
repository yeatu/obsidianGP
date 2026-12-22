"""Command line entry point for the isolated SFRA memory writer."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any

from .capture_pipeline import (
    build_capture_from_producers,
    stage_capture_bundle,
    submit_capture_bundle,
)
from .github_gitdata import GitDataError, GitHubGitDataPort
from .catalogue_trust import (
    CATALOGUE_FAMILIES,
    PREDICATE_TYPE,
    GhAttestationVerifier,
    TrustedSignerPolicy,
)
from .store import (
    DEFAULT_MEMORY_STORE_API_GETS,
    MAX_MEMORY_STORE_API_GETS,
    MemoryStore,
    MemoryStoreError,
)
from .auditor import (
    DEFAULT_MEMORY_AUDIT_API_GETS,
    MAX_MEMORY_AUDIT_API_GETS,
    MemoryAuditError,
    MemoryAuditor,
)
from .audit_contract import MAX_AUDIT_ITEMS_PER_INVOCATION
from .event_ledger import (
    DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
    MAX_EVENT_LEDGER_AUDIT_API_GETS,
    EventLedgerStreamAuditError,
    audit_event_ledger_stream,
)
from .historical_index_audit import (
    DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS,
    HistoricalIndexAuditError,
    audit_historical_index_nodes,
)
from .reader import (
    DEFAULT_MEMORY_READER_API_GETS,
    MAX_MEMORY_READER_API_GETS,
    MemoryReadError,
    MemoryReader,
)
from .capture import (
    CaptureError,
    preview_computation_artifact,
    preview_computation_artifact_batch,
)
from .canonical import content_digest, logical_record_id
from .facet_engine import (
    FacetValidationError,
    validate_assignment_review_transition,
    validate_facet_assignment,
)
from .write_request import (
    MAX_PAYLOAD_BYTES,
    MAX_REQUEST_BYTES,
    MemoryWriteRequestError,
    _parse_json_object,
    _read_regular_file,
    process_write_request,
)


def _open_pinned_directory_path(path: Path) -> int:
    """Open every directory component without following a substituted symlink."""
    required_dir_fd = (os.open, os.stat, os.mkdir, os.unlink, os.rmdir)
    supported = getattr(os, "supports_dir_fd", set())
    if any(operation not in supported for operation in required_dir_fd):
        raise OSError("descriptor-relative directory operations are unavailable")

    absolute = Path(os.path.abspath(os.fspath(path)))
    if not absolute.is_absolute() or not absolute.anchor:
        raise OSError("evidence directory path is not absolute")

    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    descriptor = os.open(absolute.anchor, flags)
    try:
        for component in absolute.parts[1:]:
            if component in {"", ".", ".."}:
                raise OSError("evidence directory path contains an unsafe component")
            child_descriptor = os.open(
                component,
                flags,
                dir_fd=descriptor,
            )
            try:
                opened = os.fstat(child_descriptor)
                named = os.stat(
                    component,
                    dir_fd=descriptor,
                    follow_symlinks=False,
                )
                if (
                    not stat.S_ISDIR(opened.st_mode)
                    or not stat.S_ISDIR(named.st_mode)
                    or stat.S_ISLNK(named.st_mode)
                    or (opened.st_dev, opened.st_ino)
                    != (named.st_dev, named.st_ino)
                ):
                    raise OSError("evidence directory component changed while opening")
            except BaseException:
                os.close(child_descriptor)
                raise
            os.close(descriptor)
            descriptor = child_descriptor
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _verify_pinned_directory_path(path: Path, descriptor: int) -> None:
    """Require the public parent pathname to still identify its pinned inode."""
    observed_descriptor = _open_pinned_directory_path(path)
    try:
        expected = os.fstat(descriptor)
        observed = os.fstat(observed_descriptor)
        if (expected.st_dev, expected.st_ino) != (observed.st_dev, observed.st_ino):
            raise OSError("evidence parent directory path no longer matches its pinned descriptor")
    finally:
        os.close(observed_descriptor)


def _verify_pinned_child_directory(
    parent_descriptor: int,
    name: str,
    child_descriptor: int,
) -> None:
    """Require one child name to retain the identity of its opened directory."""
    opened = os.fstat(child_descriptor)
    named = os.stat(
        name,
        dir_fd=parent_descriptor,
        follow_symlinks=False,
    )
    if (
        not stat.S_ISDIR(opened.st_mode)
        or not stat.S_ISDIR(named.st_mode)
        or stat.S_ISLNK(named.st_mode)
        or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
    ):
        raise OSError("evidence output directory changed after it was opened")


def _write_catalogue_audit_evidence_files(
    output_dir: Path,
    files: dict[str, bytes],
) -> None:
    """Create one private evidence directory and write only through pinned FDs."""
    bootstrap_names = {
        "current.json",
        "audit-report.json",
        "predicate.json",
    }
    successor_names = bootstrap_names | {"parent-current.json"}
    if (
        type(files) is not dict
        or set(files) not in (bootstrap_names, successor_names)
        or any(type(payload) is not bytes for payload in files.values())
        or not output_dir.name
        or output_dir.name in {".", ".."}
    ):
        raise ValueError("Catalogue bootstrap evidence file set is invalid")

    from .capture import _check_no_symlink_components

    _check_no_symlink_components(output_dir)
    parent_path = output_dir.parent
    if (
        not parent_path.exists()
        or not parent_path.is_dir()
        or parent_path.is_symlink()
        or output_dir.exists()
        or output_dir.is_symlink()
    ):
        raise ValueError("evidence output directory or parent is unsafe or already exists")

    parent_descriptor = _open_pinned_directory_path(parent_path)
    output_descriptor = -1
    created_directory = False
    created_files: list[str] = []
    directory_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    file_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        _verify_pinned_directory_path(parent_path, parent_descriptor)
        os.mkdir(output_dir.name, 0o700, dir_fd=parent_descriptor)
        created_directory = True
        output_descriptor = os.open(
            output_dir.name,
            directory_flags,
            dir_fd=parent_descriptor,
        )
        _verify_pinned_child_directory(
            parent_descriptor,
            output_dir.name,
            output_descriptor,
        )
        _verify_pinned_directory_path(parent_path, parent_descriptor)

        for name, payload in files.items():
            _verify_pinned_child_directory(
                parent_descriptor,
                output_dir.name,
                output_descriptor,
            )
            _verify_pinned_directory_path(parent_path, parent_descriptor)
            descriptor = os.open(
                name,
                file_flags,
                0o600,
                dir_fd=output_descriptor,
            )
            created_files.append(name)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    descriptor = -1
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                if descriptor >= 0:
                    os.close(descriptor)

        _verify_pinned_child_directory(
            parent_descriptor,
            output_dir.name,
            output_descriptor,
        )
        _verify_pinned_directory_path(parent_path, parent_descriptor)
        os.fsync(output_descriptor)
        os.fsync(parent_descriptor)
        _verify_pinned_child_directory(
            parent_descriptor,
            output_dir.name,
            output_descriptor,
        )
        _verify_pinned_directory_path(parent_path, parent_descriptor)
    except BaseException:
        if output_descriptor >= 0:
            for name in reversed(created_files):
                try:
                    os.unlink(name, dir_fd=output_descriptor)
                except OSError:
                    pass
            try:
                os.fsync(output_descriptor)
            except OSError:
                pass
            if created_directory:
                try:
                    _verify_pinned_child_directory(
                        parent_descriptor,
                        output_dir.name,
                        output_descriptor,
                    )
                    os.rmdir(output_dir.name, dir_fd=parent_descriptor)
                    os.fsync(parent_descriptor)
                except OSError:
                    pass
        raise
    finally:
        if output_descriptor >= 0:
            os.close(output_descriptor)
        os.close(parent_descriptor)

_CATALOGUE_TRUST_ENV_FIELDS = {
    "repository_id": "SFRA_CATALOGUE_TRUST_REPOSITORY_ID",
    "repository_owner_id": "SFRA_CATALOGUE_TRUST_REPOSITORY_OWNER_ID",
    "signer_workflow": "SFRA_CATALOGUE_TRUST_SIGNER_WORKFLOW",
    "signer_digest": "SFRA_CATALOGUE_TRUST_SIGNER_DIGEST",
    "audit_profile_sha256": "SFRA_CATALOGUE_TRUST_AUDIT_PROFILE_SHA256",
}


def _catalogue_trust_policy_from_environment(
    repository: str,
) -> TrustedSignerPolicy | None:
    """Load one complete, explicitly pinned trust policy or remain fail-closed."""
    values = {
        field: os.environ.get(variable)
        for field, variable in _CATALOGUE_TRUST_ENV_FIELDS.items()
    }
    configured = [value is not None for value in values.values()]
    if not any(configured):
        return None
    if not all(configured) or any(
        type(value) is not str or not value.strip()
        for value in values.values()
    ):
        raise ValueError("Catalogue trust environment must define every pinned signer field")
    return TrustedSignerPolicy(
        repository=repository,
        repository_id=values["repository_id"],
        repository_owner_id=values["repository_owner_id"],
        signer_workflow=values["signer_workflow"],
        signer_digest=values["signer_digest"],
        predicate_type=PREDICATE_TYPE,
        audit_profile_sha256=values["audit_profile_sha256"],
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sfra-memory")
    commands = parser.add_subparsers(dest="command", required=True)
    consume = commands.add_parser("consume", help="validate and persist one inbox request")
    consume.add_argument("--request-file", required=True)
    consume.add_argument("--inbox-root", required=True)
    consume.add_argument("--repository", required=True)
    consume.add_argument("--authenticated-actor", required=True)
    consume.add_argument(
        "--max-api-gets",
        type=int,
        default=DEFAULT_MEMORY_STORE_API_GETS,
        help=(
            "maximum GitHub commit/tree/blob GET attempts for this write "
            f"(default: {DEFAULT_MEMORY_STORE_API_GETS}, "
            f"maximum: {MAX_MEMORY_STORE_API_GETS})"
        ),
    )

    audit = commands.add_parser("audit", help="verify one exact sfra-memory snapshot")
    audit.add_argument("--repository", required=True)
    audit.add_argument("--commit-sha")
    audit.add_argument(
        "--max-api-gets",
        type=int,
        default=DEFAULT_MEMORY_AUDIT_API_GETS,
        help=(
            "maximum shared GitHub commit/tree/blob GET attempts "
            f"(default: {DEFAULT_MEMORY_AUDIT_API_GETS}, "
            f"hard maximum: {MAX_MEMORY_AUDIT_API_GETS})"
        ),
    )

    event_audit = commands.add_parser(
        "audit-event-ledger",
        help="verify one exact candidate v2 EventLedger snapshot (read-only)",
    )
    event_audit.add_argument("--repository", required=True)
    event_audit.add_argument("--commit-sha", required=True, help="full exact commit SHA; branch-head lookup is never used")
    event_audit.add_argument("--page-size", type=int, default=256)
    event_audit.add_argument("--scan-orphan-event-records", action="store_true")
    event_audit.add_argument("--scan-orphan-payload-chunks", action="store_true")
    event_audit.add_argument("--scan-orphan-taxonomy-snapshots", action="store_true")
    event_audit.add_argument("--scan-orphan-facet-assignment-references", action="store_true")
    event_audit.add_argument(
        "--scan-catalogue-objects",
        action="store_true",
        help="reconcile candidate catalogue family roots with content-addressed object files",
    )
    event_audit.add_argument("--resume-cursor", help="untrusted event-page replay cursor returned by a partial audit")
    event_audit.add_argument(
        "--phase-resume-cursor",
        help="untrusted replay cursor for one selected terminal inventory phase; do not combine with --resume-cursor",
    )
    event_audit.add_argument("--max-pages", type=int, help="maximum new event pages to verify in this invocation")
    event_audit.add_argument("--max-work-pages", type=int, help="maximum event pages to read in this invocation, including replay")
    event_audit.add_argument(
        "--max-items-per-invocation",
        type=int,
        default=MAX_AUDIT_ITEMS_PER_INVOCATION,
        help=f"maximum inventory files/objects across all requested scans in this invocation (default: {MAX_AUDIT_ITEMS_PER_INVOCATION})",
    )
    event_audit.add_argument(
        "--max-phase-items-per-invocation",
        type=int,
        help="maximum new items in the selected terminal inventory phase; requires finite --max-work-pages",
    )
    event_audit.add_argument(
        "--max-api-gets",
        type=int,
        default=DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
        help=(
            "maximum GitHub commit/tree/blob GET attempts in this invocation "
            f"(default: {DEFAULT_EVENT_LEDGER_AUDIT_API_GETS}, "
            f"maximum: {MAX_EVENT_LEDGER_AUDIT_API_GETS})"
        ),
    )

    historical_audit = commands.add_parser(
        "audit-historical-index",
        help="verify retained candidate B+ roots and node reachability at one exact commit (read-only)",
    )
    historical_audit.add_argument("--repository", required=True)
    historical_audit.add_argument(
        "--commit-sha",
        required=True,
        help="full exact commit SHA; branch-head lookup is never used",
    )
    historical_audit.add_argument(
        "--max-api-gets",
        type=int,
        default=DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS,
        help="maximum GitHub REST GET attempts for this audit (default: 800; hard maximum: 4096)",
    )

    bootstrap_audit = commands.add_parser(
        "audit-catalogue-bootstrap",
        help="build complete read-only Catalogue bootstrap evidence for one exact commit",
    )
    bootstrap_audit.add_argument("--repository", required=True)
    bootstrap_audit.add_argument(
        "--commit-sha",
        required=True,
        help="full exact sfra-memory commit SHA; branch-head lookup is never used",
    )
    bootstrap_audit.add_argument(
        "--evidence-dir",
        required=True,
        help="new local directory for current.json, audit-report.json and predicate.json",
    )
    bootstrap_audit.add_argument(
        "--max-event-api-gets",
        type=int,
        default=DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
        help="bounded GitHub GET ceiling for EventLedger and terminal inventory phases",
    )
    bootstrap_audit.add_argument(
        "--max-historical-api-gets",
        type=int,
        default=DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS,
        help="bounded GitHub GET ceiling for Historical Index reachability",
    )

    successor_audit = commands.add_parser(
        "audit-catalogue-successor",
        help="build complete read-only successor evidence for one exact Store append commit",
    )
    successor_audit.add_argument("--repository", required=True)
    successor_audit.add_argument(
        "--parent-commit-sha",
        required=True,
        help="full exact parent memory commit SHA",
    )
    successor_audit.add_argument(
        "--commit-sha",
        required=True,
        help="full exact child Store commit SHA; branch-head lookup is never used",
    )
    successor_audit.add_argument(
        "--family",
        required=True,
        choices=CATALOGUE_FAMILIES,
        help="the single Catalogue family appended by the exact Store commit",
    )
    successor_audit.add_argument(
        "--inserted-digest",
        required=True,
        help="full sha256:<hex> digest of the inserted logical record",
    )
    successor_audit.add_argument(
        "--evidence-dir",
        required=True,
        help="new local directory for parent/current audit and successor predicate evidence",
    )
    successor_audit.add_argument(
        "--max-event-api-gets",
        type=int,
        default=DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
        help="bounded GitHub GET ceiling for child EventLedger/inventory audit",
    )
    successor_audit.add_argument(
        "--max-historical-api-gets",
        type=int,
        default=DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS,
        help="bounded GitHub GET ceiling for child Historical Index reachability",
    )
    successor_audit.add_argument(
        "--max-proof-api-gets",
        type=int,
        default=1200,
        help="bounded GitHub GET ceiling for parent verification and successor proof",
    )
    successor_audit.add_argument(
        "--max-proof-tree-gets",
        type=int,
        default=512,
        help="bounded Git Tree GET ceiling for the successor path-copy proof",
    )
    successor_audit.add_argument(
        "--max-path-node-reads",
        type=int,
        default=768,
        help="maximum immutable Catalogue node reads for the selected-family path-copy proof",
    )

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

    capture = commands.add_parser(
        "capture-producers",
        help="build an E1/E2/B1 batch; default is preview-only, --stage-dir is explicit",
    )
    capture.add_argument("--e1-state-dir", required=True)
    capture.add_argument("--e2-source-db", help="defaults to <e1-state-dir>/state/structure.sqlite3")
    capture.add_argument("--query", required=True)
    capture.add_argument("--source-commit", required=True, help="pinned 40-character main commit SHA")
    capture.add_argument("--request-prefix", required=True)
    capture.add_argument("--budget-tokens", type=int, default=8192)
    capture.add_argument("--limit", type=int, default=20)
    capture.add_argument("--entity-config")
    capture.add_argument("--created-at")
    capture.add_argument("--stage-dir", help="explicitly write a local, immutable capture bundle")

    submit = commands.add_parser(
        "submit-bundle",
        help="append a staged bundle to a local inbox; does not push or contact GitHub",
    )
    submit.add_argument("--bundle-root", required=True)
    submit.add_argument("--inbox-root", required=True)

    query = commands.add_parser(
        "query-artifacts",
        help="read-only metadata query pinned to one exact sfra-memory commit",
    )
    query.add_argument("--repository", default="yeatu/obsidianGP")
    query.add_argument("--commit-sha", help="optional exact sfra-memory commit SHA; defaults to the observed branch head")
    query.add_argument("--artifact-kind")
    query.add_argument("--source-commit-sha")
    query.add_argument("--source-repository")
    query.add_argument("--source-branch")
    query.add_argument("--source-scope")
    query.add_argument("--snapshot-id")
    query.add_argument("--producer-component")
    query.add_argument("--producer-version")
    query.add_argument("--node-id")
    query.add_argument("--node-content-hash")
    query.add_argument("--node-role")
    query.add_argument("--interaction-ref")
    query.add_argument(
        "--facet", dest="facets", action="append", default=[],
        help='required facet as JSON: {"facet_id":"...","value":"..."}; repeatable',
    )
    query.add_argument(
        "--exclude-facet", dest="exclude_facets", action="append", default=[],
        help='excluded facet as JSON: {"facet_id":"...","value":"..."}; repeatable',
    )
    query.add_argument("--mode", choices=("all", "any"), default="all")
    query.add_argument(
        "--state", dest="states", action="append",
        choices=("confirmed", "proposed", "rejected", "disputed", "superseded"),
        help="facet state to include; repeatable; defaults to confirmed",
    )
    query.add_argument("--include-descendants", action="store_true")
    query.add_argument("--limit", type=int, default=100)

    knowledge_query = commands.add_parser(
        "query-knowledge",
        help="read-only metadata query for knowledge records pinned to one exact sfra-memory commit",
    )
    knowledge_query.add_argument("--repository", default="yeatu/obsidianGP")
    knowledge_query.add_argument("--commit-sha", help="optional exact sfra-memory commit SHA; defaults to the observed branch head")
    knowledge_query.add_argument(
        "--facet", dest="facets", action="append", default=[],
        help='required facet as JSON: {"facet_id":"...","value":"..."}; repeatable',
    )
    knowledge_query.add_argument(
        "--exclude-facet", dest="exclude_facets", action="append", default=[],
        help='excluded facet as JSON: {"facet_id":"...","value":"..."}; repeatable',
    )
    knowledge_query.add_argument("--mode", choices=("all", "any"), default="all")
    knowledge_query.add_argument(
        "--state", dest="states", action="append",
        choices=("confirmed", "proposed", "rejected", "disputed", "superseded"),
        help="facet state to include; repeatable; defaults to confirmed",
    )
    knowledge_query.add_argument("--include-descendants", action="store_true")
    knowledge_query.add_argument("--limit", type=int, default=100)

    list_entities = commands.add_parser(
        "list-entities",
        help="list latest entity identities from one exact sfra-memory commit",
    )
    list_entities.add_argument("--repository", default="yeatu/obsidianGP")
    list_entities.add_argument("--commit-sha", help="optional exact sfra-memory commit SHA; defaults to the observed branch head")
    list_entities.add_argument("--entity-type")
    list_entities.add_argument("--namespace")
    list_entities.add_argument("--limit", type=int, default=100)

    resolve_entity = commands.add_parser(
        "resolve-entity",
        help="resolve an exact entity ID or alias without guessing across collisions",
    )
    resolve_entity.add_argument("--repository", default="yeatu/obsidianGP")
    resolve_entity.add_argument("--commit-sha", help="optional exact sfra-memory commit SHA; defaults to the observed branch head")
    resolve_entity.add_argument("--identifier", required=True)
    resolve_entity.add_argument("--entity-type")
    resolve_entity.add_argument("--namespace")
    resolve_entity.add_argument("--language")
    resolve_entity.add_argument("--scope")

    query_relations = commands.add_parser(
        "query-relations",
        help="list one-hop entity relation edges from one exact sfra-memory commit",
    )
    query_relations.add_argument("--repository", default="yeatu/obsidianGP")
    query_relations.add_argument("--commit-sha", help="optional exact sfra-memory commit SHA; defaults to the observed branch head")
    query_relations.add_argument("--entity-id")
    query_relations.add_argument("--relation-type")
    query_relations.add_argument("--direction", choices=("both", "outgoing", "incoming"), default="both")

    memory_query = commands.add_parser(
        "query-memory",
        help="search knowledge, interaction and computation records in one exact pinned facet view",
    )
    memory_query.add_argument("--repository", default="yeatu/obsidianGP")
    memory_query.add_argument("--commit-sha", help="optional exact sfra-memory commit SHA; defaults to the observed branch head")
    memory_query.add_argument(
        "--facet", dest="facets", action="append", default=[],
        help='required facet as JSON: {"facet_id":"...","value":"..."}; repeatable',
    )
    memory_query.add_argument(
        "--exclude-facet", dest="exclude_facets", action="append", default=[],
        help='excluded facet as JSON: {"facet_id":"...","value":"..."}; repeatable',
    )
    memory_query.add_argument("--mode", choices=("all", "any"), default="all")
    memory_query.add_argument(
        "--state", dest="states", action="append",
        choices=("confirmed", "proposed", "rejected", "disputed", "superseded"),
        help="facet state to include; repeatable; defaults to confirmed",
    )
    memory_query.add_argument(
        "--family", dest="families", action="append",
        choices=("knowledge", "interactions", "artifacts"),
        help="record family to include; repeatable; defaults to all three",
    )
    memory_query.add_argument("--include-descendants", action="store_true")
    memory_query.add_argument("--limit", type=int, default=100)

    review_queue = commands.add_parser(
        "facet-review-queue",
        help="inspect facet assignments for owner review without exposing evidence or source identifiers",
    )
    review_queue.add_argument("--repository", default="yeatu/obsidianGP")
    review_queue.add_argument("--commit-sha", help="optional exact sfra-memory commit SHA; defaults to the observed branch head")
    review_queue.add_argument(
        "--state", dest="states", action="append",
        choices=("confirmed", "proposed", "rejected", "disputed", "superseded"),
        help="assignment state to include; repeatable; defaults to proposed",
    )
    review_queue.add_argument(
        "--facet-id", dest="facet_ids", action="append", default=[],
        help="limit the queue to one or more exact facet IDs; repeatable",
    )
    review_queue.add_argument(
        "--target-type", dest="target_types", action="append", default=[],
        help="limit the queue to one or more target types; repeatable",
    )
    review_queue.add_argument("--limit", type=int, default=1000)

    review_preview = commands.add_parser(
        "facet-review-preview",
        help="preview one exact owner review transition without creating a request or decision",
    )
    review_preview.add_argument("--repository", default="yeatu/obsidianGP")
    review_preview.add_argument("--commit-sha", help="optional exact sfra-memory commit SHA; defaults to the observed branch head")
    review_preview.add_argument("--assignment-id", required=True, help="exact sha256 logical ID of one proposed assignment")
    review_preview.add_argument(
        "--outcome",
        required=True,
        choices=("confirmed", "rejected", "disputed"),
        help="one hypothetical outcome to validate; this command never writes it",
    )

    for read_command in (
        query,
        knowledge_query,
        list_entities,
        resolve_entity,
        query_relations,
        memory_query,
        review_queue,
        review_preview,
    ):
        read_command.add_argument(
            "--max-api-gets",
            type=int,
            default=DEFAULT_MEMORY_READER_API_GETS,
            help=(
                "maximum GitHub commit/tree/blob GET attempts for this Reader "
                f"(default: {DEFAULT_MEMORY_READER_API_GETS}, "
                f"maximum: {MAX_MEMORY_READER_API_GETS})"
            ),
        )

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


def _capture_producers(args: argparse.Namespace) -> int:
    e2_database = args.e2_source_db or str(
        Path(args.e1_state_dir).expanduser() / "state" / "structure.sqlite3"
    )
    try:
        artifacts, preview = build_capture_from_producers(
            e1_state_dir=args.e1_state_dir,
            e2_source_database=e2_database,
            query=args.query,
            source_commit_sha=args.source_commit,
            request_prefix=args.request_prefix,
            budget_tokens=args.budget_tokens,
            result_limit=args.limit,
            entity_config=args.entity_config,
            created_at=args.created_at,
        )
        result = {
            **preview,
            "bundle_staged": False,
            "stage_files_written": False,
            "github_push_performed": False,
        }
        if args.stage_dir:
            staged = stage_capture_bundle(args.stage_dir, artifacts, preview)
            result.update({
                "bundle_staged": True,
                "stage_files_written": True,
                "bundle_manifest_sha256": staged["manifest_sha256"],
                "staged_artifact_count": staged["artifact_count"],
            })
    except Exception:
        print("SFRA_MEMORY_PRODUCER_CAPTURE_FAILED", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


def _submit_bundle(args: argparse.Namespace) -> int:
    try:
        result = submit_capture_bundle(args.bundle_root, args.inbox_root)
    except Exception:
        print("SFRA_MEMORY_LOCAL_BUNDLE_SUBMIT_FAILED", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0



def _parse_query_facets(values: list[str]) -> list[dict[str, str]]:
    parsed: list[dict[str, str]] = []
    for raw in values:
        item = _parse_json_object(raw.encode("utf-8"), "facet filter")
        if (
            set(item) != {"facet_id", "value"}
            or any(
                not isinstance(item[field], str)
                or not item[field]
                or item[field] != item[field].strip()
                for field in ("facet_id", "value")
            )
        ):
            raise ValueError("facet filter must contain only non-empty facet_id and value")
        parsed.append({"facet_id": item["facet_id"], "value": item["value"]})
    return parsed


def _artifact_query_metadata(item: dict) -> dict:
    record = item.get("record")
    if not isinstance(record, dict):
        raise ValueError("artifact query result has no record")
    source = record.get("source_binding")
    producer = record.get("producer")
    payload = record.get("payload")
    node_refs = record.get("node_refs", [])
    interaction_refs = record.get("interaction_refs", [])
    assignments = item.get("facet_assignments", [])
    if (
        not isinstance(source, dict)
        or not isinstance(producer, dict)
        or not isinstance(payload, dict)
        or not isinstance(node_refs, list)
        or not isinstance(interaction_refs, list)
        or not isinstance(assignments, list)
    ):
        raise ValueError("artifact query result metadata is malformed")

    def project(mapping: dict, fields: tuple[str, ...]) -> dict:
        return {
            field: mapping[field]
            for field in fields
            if isinstance(mapping.get(field), str) and mapping[field]
        }

    safe_assignments = []
    for assignment in assignments:
        if not isinstance(assignment, dict):
            raise ValueError("artifact facet assignment is malformed")
        projected = project(
            assignment, ("facet_id", "value", "state", "origin")
        )
        if len(projected) != 4:
            raise ValueError("artifact facet assignment is incomplete")
        confidence = assignment.get("confidence")
        if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
            projected["confidence"] = confidence
        safe_assignments.append(projected)

    parts = payload.get("parts", [])
    if not isinstance(parts, list):
        raise ValueError("artifact payload part list is malformed")
    payload_metadata = {
        **project(payload, ("sha256", "media_type")),
        "byte_size": payload.get("byte_size"),
        "part_count": len(parts),
    }
    if type(payload_metadata["byte_size"]) is not int:
        raise ValueError("artifact payload size is malformed")

    return {
        "object_sha256": item.get("object_sha256"),
        "artifact_id": record.get("artifact_id"),
        "artifact_kind": record.get("artifact_kind"),
        "source_binding": project(
            source, ("repository", "branch", "commit_sha", "snapshot_id")
        ),
        "producer": project(producer, ("component", "version", "schema_version")),
        "payload": payload_metadata,
        "node_ref_count": len(node_refs),
        "interaction_ref_count": len(interaction_refs),
        "facet_assignments": safe_assignments,
    }


def _resolve_memory_commit(port: Any, requested_sha: str | None) -> str:
    """Validate a caller-pinned commit or resolve one branch head exactly once."""
    memory_commit_sha = requested_sha if requested_sha is not None else port.branch_head("sfra-memory")
    if (
        not isinstance(memory_commit_sha, str)
        or len(memory_commit_sha) != 40
        or any(ch not in "0123456789abcdef" for ch in memory_commit_sha)
    ):
        raise MemoryReadError("sfra-memory commit SHA must be 40 lowercase hexadecimal characters")
    return memory_commit_sha


def _query_artifacts(args: argparse.Namespace) -> int:
    try:
        required_facets = _parse_query_facets(args.facets)
        excluded_facets = _parse_query_facets(args.exclude_facets)
    except (MemoryWriteRequestError, ValueError, UnicodeError):
        print("SFRA_MEMORY_ARTIFACT_QUERY_FAILED", file=sys.stderr)
        return 1

    states = tuple(args.states or ("confirmed",))
    has_facet_filter = bool(required_facets or excluded_facets)
    if ("proposed" in states and not has_facet_filter) or (
        args.include_descendants and not has_facet_filter
    ):
        print("SFRA_MEMORY_ARTIFACT_QUERY_FAILED", file=sys.stderr)
        return 1

    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("SFRA_MEMORY_CONFIGURATION_ERROR", file=sys.stderr)
        return 2
    if args.repository != "yeatu/obsidianGP":
        print("SFRA_MEMORY_REPOSITORY_REJECTED", file=sys.stderr)
        return 2

    try:
        port = GitHubGitDataPort(args.repository, token)
        reader = MemoryReader(
            port,
            max_api_gets=getattr(args, "max_api_gets", DEFAULT_MEMORY_READER_API_GETS),
        )
        memory_commit_sha = _resolve_memory_commit(reader.port, args.commit_sha)
        matches = reader.query_artifacts(
            artifact_kind=args.artifact_kind,
            source_commit_sha=args.source_commit_sha,
            source_repository=args.source_repository,
            source_branch=args.source_branch,
            source_scope=args.source_scope,
            snapshot_id=args.snapshot_id,
            producer_component=args.producer_component,
            producer_version=args.producer_version,
            node_id=args.node_id,
            node_content_hash=args.node_content_hash,
            node_role=args.node_role,
            interaction_ref=args.interaction_ref,
            required_facets=required_facets,
            mode=args.mode,
            exclude=excluded_facets,
            states=states,
            include_descendants=args.include_descendants,
            limit=args.limit,
            commit_sha=memory_commit_sha,
        )
        artifacts = [_artifact_query_metadata(item) for item in matches]
    except Exception:
        print("SFRA_MEMORY_ARTIFACT_QUERY_FAILED", file=sys.stderr)
        return 1

    report = {
        "memory_commit_sha": memory_commit_sha,
        "match_count": len(artifacts),
        "payload_contents_included": False,
        "source_paths_included": False,
        "node_ids_included": False,
        "artifacts": artifacts,
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _knowledge_query_metadata(item: dict) -> dict:
    record = item.get("record")
    if not isinstance(record, dict):
        raise ValueError("knowledge query result has no record")
    source = record.get("source")
    body = record.get("body")
    assignments = item.get("facet_assignments", [])
    if (
        source is not None and not isinstance(source, dict)
    ) or not isinstance(body, dict) or not isinstance(assignments, list):
        raise ValueError("knowledge query result metadata is malformed")

    def project(mapping: dict, fields: tuple[str, ...]) -> dict:
        return {
            field: mapping[field]
            for field in fields
            if isinstance(mapping.get(field), str) and mapping[field]
        }

    entities = body.get("entities", [])
    relations = body.get("relations", [])
    if not isinstance(entities, list) or not isinstance(relations, list):
        raise ValueError("knowledge body metadata is malformed")

    safe_assignments = []
    for assignment in assignments:
        if not isinstance(assignment, dict):
            raise ValueError("knowledge facet assignment is malformed")
        projected = project(
            assignment,
            ("assignment_id", "facet_id", "state", "origin"),
        )
        if len(projected) != 4:
            raise ValueError("knowledge facet assignment is incomplete")
        value = assignment.get("value")
        if isinstance(value, (str, int, float, bool)) or value is None:
            projected["value"] = value
        confidence = assignment.get("confidence")
        if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
            projected["confidence"] = confidence
        taxonomy = assignment.get("taxonomy")
        if isinstance(taxonomy, dict):
            projected["taxonomy"] = {
                **project(taxonomy, ("taxonomy_id",)),
                **({"version": taxonomy["version"]} if type(taxonomy.get("version")) is int else {}),
            }
        safe_assignments.append(projected)

    metadata = {
        "label": body.get("label") if isinstance(body.get("label"), str) else None,
        "language": body.get("language") if isinstance(body.get("language"), str) else None,
        "entity_count": len(entities),
        "relation_count": len(relations),
    }
    source_metadata = project(
        source or {},
        ("repository", "branch", "commit_sha", "document_hash", "content_hash"),
    )
    record_kind = record.get("record_kind")
    record_id = record.get("record_id")
    created_at = record.get("created_at")
    object_sha256 = item.get("object_sha256")
    if not all(isinstance(value, str) and value for value in (
        record_kind, record_id, created_at, object_sha256
    )):
        raise ValueError("knowledge record identity metadata is incomplete")

    return {
        "object_sha256": object_sha256,
        "record_id": record_id,
        "record_kind": record_kind,
        "created_at": created_at,
        "source": source_metadata,
        "body_metadata": metadata,
        "facet_assignments": safe_assignments,
    }


def _query_knowledge(args: argparse.Namespace) -> int:
    try:
        required_facets = _parse_query_facets(args.facets)
        excluded_facets = _parse_query_facets(args.exclude_facets)
    except (MemoryWriteRequestError, ValueError, UnicodeError):
        print("SFRA_MEMORY_KNOWLEDGE_QUERY_FAILED", file=sys.stderr)
        return 1

    states = tuple(args.states or ("confirmed",))
    has_facet_filter = bool(required_facets or excluded_facets)
    if ("proposed" in states and not has_facet_filter) or (
        args.include_descendants and not has_facet_filter
    ):
        print("SFRA_MEMORY_KNOWLEDGE_QUERY_FAILED", file=sys.stderr)
        return 1

    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("SFRA_MEMORY_CONFIGURATION_ERROR", file=sys.stderr)
        return 2
    if args.repository != "yeatu/obsidianGP":
        print("SFRA_MEMORY_REPOSITORY_REJECTED", file=sys.stderr)
        return 2

    try:
        port = GitHubGitDataPort(args.repository, token)
        reader = MemoryReader(
            port,
            max_api_gets=getattr(args, "max_api_gets", DEFAULT_MEMORY_READER_API_GETS),
        )
        memory_commit_sha = _resolve_memory_commit(reader.port, args.commit_sha)
        result = reader.query_knowledge_records(
            required_facets=required_facets,
            mode=args.mode,
            exclude=excluded_facets,
            states=states,
            include_descendants=args.include_descendants,
            limit=args.limit,
            commit_sha=memory_commit_sha,
        )
        if not isinstance(result, dict) or result.get("memory_commit_sha") != memory_commit_sha:
            raise MemoryReadError("knowledge query did not retain the pinned memory commit")
        if (
            not isinstance(result.get("results"), list)
            or type(result.get("total_matches")) is not int
            or not isinstance(result.get("taxonomy_id"), str)
            or type(result.get("taxonomy_version")) is not int
        ):
            raise MemoryReadError("knowledge query result metadata is malformed")
        records = [_knowledge_query_metadata(item) for item in result["results"]]
    except Exception:
        print("SFRA_MEMORY_KNOWLEDGE_QUERY_FAILED", file=sys.stderr)
        return 1

    report = {
        "memory_commit_sha": memory_commit_sha,
        "taxonomy": {
            "taxonomy_id": result["taxonomy_id"],
            "version": result["taxonomy_version"],
        },
        "match_mode": args.mode,
        "assignment_states": list(states),
        "match_count": len(records),
        "total_matches": result["total_matches"],
        "record_contents_included": False,
        "source_paths_included": False,
        "node_ids_included": False,
        "facet_evidence_included": False,
        "entity_details_included": False,
        "records": records,
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _interaction_query_metadata(item: dict) -> dict:
    record = item.get("record")
    assignments = item.get("facet_assignments", [])
    if not isinstance(record, dict) or not isinstance(assignments, list):
        raise ValueError("interaction query result metadata is malformed")

    interaction_id = record.get("interaction_id")
    created_at = record.get("created_at")
    capture_mode = record.get("capture_mode")
    state = record.get("state")
    sequence = record.get("sequence")
    object_sha256 = item.get("object_sha256")
    if not all(isinstance(value, str) and value for value in (
        interaction_id, created_at, capture_mode, state, object_sha256
    )) or type(sequence) is not int:
        raise ValueError("interaction query identity metadata is incomplete")

    safe_assignments = []
    for assignment in assignments:
        if not isinstance(assignment, dict):
            raise ValueError("interaction facet assignment is malformed")
        projected = {
            field: assignment[field]
            for field in ("assignment_id", "facet_id", "state", "origin")
            if isinstance(assignment.get(field), str) and assignment[field]
        }
        if len(projected) != 4:
            raise ValueError("interaction facet assignment is incomplete")
        value = assignment.get("value")
        if isinstance(value, (str, int, float, bool)) or value is None:
            projected["value"] = value
        confidence = assignment.get("confidence")
        if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
            projected["confidence"] = confidence
        taxonomy = assignment.get("taxonomy")
        if isinstance(taxonomy, dict):
            taxonomy_projection = {}
            if isinstance(taxonomy.get("taxonomy_id"), str):
                taxonomy_projection["taxonomy_id"] = taxonomy["taxonomy_id"]
            if type(taxonomy.get("version")) is int:
                taxonomy_projection["version"] = taxonomy["version"]
            projected["taxonomy"] = taxonomy_projection
        safe_assignments.append(projected)

    return {
        "interaction_id": interaction_id,
        "object_sha256": object_sha256,
        "sequence": sequence,
        "created_at": created_at,
        "capture_mode": capture_mode,
        "state": state,
        "facet_assignments": safe_assignments,
    }


def _query_memory(args: argparse.Namespace) -> int:
    try:
        required_facets = _parse_query_facets(args.facets)
        excluded_facets = _parse_query_facets(args.exclude_facets)
    except (MemoryWriteRequestError, ValueError, UnicodeError):
        print("SFRA_MEMORY_COMBINED_QUERY_FAILED", file=sys.stderr)
        return 1

    states = tuple(args.states or ("confirmed",))
    families = tuple(args.families or ("knowledge", "interactions", "artifacts"))
    has_facet_filter = bool(required_facets or excluded_facets)
    if not has_facet_filter or ("proposed" in states and not has_facet_filter) or (
        args.include_descendants and not has_facet_filter
    ):
        print("SFRA_MEMORY_COMBINED_QUERY_FAILED", file=sys.stderr)
        return 1
    if type(args.limit) is not int or not 1 <= args.limit <= 500 or len(set(families)) != len(families):
        print("SFRA_MEMORY_COMBINED_QUERY_FAILED", file=sys.stderr)
        return 1

    reader, memory_commit_sha, error = _pinned_memory_reader(args)
    if error is not None:
        return error
    try:
        result = reader.query_memory_records(
            required_facets=required_facets,
            mode=args.mode,
            exclude=excluded_facets,
            states=states,
            families=families,
            include_descendants=args.include_descendants,
            limit=args.limit,
            commit_sha=memory_commit_sha,
        )
        if (
            not isinstance(result, dict)
            or result.get("memory_commit_sha") != memory_commit_sha
            or not isinstance(result.get("results"), list)
            or type(result.get("match_count")) is not int
            or not isinstance(result.get("taxonomy_id"), str)
            or type(result.get("taxonomy_version")) is not int
            or not isinstance(result.get("family_match_counts"), dict)
            or type(result.get("candidate_window_full")) is not bool
            or result.get("total_matches") is not None and type(result.get("total_matches")) is not int
            or result.get("total_matches_lower_bound") is not None and type(result.get("total_matches_lower_bound")) is not int
        ):
            raise MemoryReadError("combined memory query result metadata is malformed")

        projected = []
        for item in result["results"]:
            if not isinstance(item, dict) or item.get("family") not in families:
                raise MemoryReadError("combined memory query returned an unexpected record family")
            if item["family"] == "knowledge":
                safe = _knowledge_query_metadata(item)
            elif item["family"] == "interactions":
                safe = _interaction_query_metadata(item)
            elif item["family"] == "artifacts":
                safe = _artifact_query_metadata(item)
            else:
                raise MemoryReadError("combined memory query returned an unsupported family")
            projected.append({"family": item["family"], **safe})
    except Exception:
        print("SFRA_MEMORY_COMBINED_QUERY_FAILED", file=sys.stderr)
        return 1

    report = {
        "memory_commit_sha": memory_commit_sha,
        "taxonomy": {
            "taxonomy_id": result["taxonomy_id"],
            "version": result["taxonomy_version"],
        },
        "match_mode": args.mode,
        "assignment_states": list(states),
        "families": list(families),
        "family_match_counts": result["family_match_counts"],
        "match_count": len(projected),
        "total_matches": result.get("total_matches"),
        "total_matches_lower_bound": result.get("total_matches_lower_bound"),
        "candidate_window_full": result["candidate_window_full"],
        "record_contents_included": False,
        "transcript_contents_included": False,
        "source_paths_included": False,
        "node_ids_included": False,
        "facet_evidence_included": False,
        "entity_details_included": False,
        "relation_details_included": False,
        "results": projected,
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _pinned_memory_reader(args: argparse.Namespace):
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("SFRA_MEMORY_CONFIGURATION_ERROR", file=sys.stderr)
        return None, None, 2
    if args.repository != "yeatu/obsidianGP":
        print("SFRA_MEMORY_REPOSITORY_REJECTED", file=sys.stderr)
        return None, None, 2
    try:
        port = GitHubGitDataPort(args.repository, token)
        reader = MemoryReader(
            port,
            max_api_gets=getattr(args, "max_api_gets", DEFAULT_MEMORY_READER_API_GETS),
        )
        memory_commit_sha = _resolve_memory_commit(
            reader.port,
            getattr(args, "commit_sha", None),
        )
        return reader, memory_commit_sha, None
    except Exception:
        print("SFRA_MEMORY_READ_FAILED", file=sys.stderr)
        return None, None, 1


def _list_entities(args: argparse.Namespace) -> int:
    if type(args.limit) is not int or not 1 <= args.limit <= 1000:
        print("SFRA_MEMORY_ENTITY_QUERY_FAILED", file=sys.stderr)
        return 1
    reader, memory_commit_sha, error = _pinned_memory_reader(args)
    if error is not None:
        return error
    try:
        result = reader.list_entity_registry(commit_sha=memory_commit_sha)
        if result.get("memory_commit_sha") != memory_commit_sha or not isinstance(result.get("entities"), list):
            raise MemoryReadError("entity registry result is not pinned to the observed commit")
        entities = []
        for item in result["entities"]:
            descriptor = item.get("entity")
            if not isinstance(descriptor, dict):
                raise MemoryReadError("entity registry projection is malformed")
            entities.append({
                "entity_id": item.get("entity_id"),
                "record_id": item.get("record_id"),
                "object_sha256": item.get("object_sha256"),
                "namespace": descriptor.get("namespace"),
                "entity_type": descriptor.get("entity_type"),
                "preferred_label": descriptor.get("preferred_label"),
                "alias_count": len(descriptor.get("aliases", [])),
            })
        if args.entity_type:
            entities = [item for item in entities if item["entity_type"] == args.entity_type]
        if args.namespace:
            entities = [item for item in entities if item["namespace"] == args.namespace]
    except Exception:
        print("SFRA_MEMORY_ENTITY_QUERY_FAILED", file=sys.stderr)
        return 1
    report = {
        "memory_commit_sha": memory_commit_sha,
        "entity_count": len(entities),
        "total_entity_count": result["entity_count"],
        "relation_count": result["relation_count"],
        "entities": entities[:args.limit],
        "entity_content_included": False,
        "source_paths_included": False,
        "aliases_included": False,
        "relation_details_included": False,
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _resolve_entity(args: argparse.Namespace) -> int:
    reader, memory_commit_sha, error = _pinned_memory_reader(args)
    if error is not None:
        return error
    try:
        result = reader.resolve_entity(
            args.identifier,
            entity_type=args.entity_type,
            namespace=args.namespace,
            language=args.language,
            scope=args.scope,
            commit_sha=memory_commit_sha,
        )
        if result.get("memory_commit_sha") != memory_commit_sha or not isinstance(result.get("candidates"), list):
            raise MemoryReadError("entity resolution result is not pinned to the observed commit")
        candidates = []
        for item in result["candidates"]:
            candidates.append({
                field: item[field]
                for field in ("entity_id", "entity_type", "namespace", "preferred_label", "record_id", "object_sha256")
                if isinstance(item.get(field), str) and item[field]
            })
    except Exception:
        print("SFRA_MEMORY_ENTITY_RESOLUTION_FAILED", file=sys.stderr)
        return 1
    report = {
        "memory_commit_sha": memory_commit_sha,
        "query": args.identifier,
        "status": result.get("status"),
        "match_count": len(candidates),
        "candidates": candidates,
        "entity_content_included": False,
        "source_paths_included": False,
        "aliases_included": False,
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _query_relations(args: argparse.Namespace) -> int:
    reader, memory_commit_sha, error = _pinned_memory_reader(args)
    if error is not None:
        return error
    try:
        result = reader.list_entity_relations(
            args.entity_id,
            relation_type=args.relation_type,
            direction=args.direction,
            commit_sha=memory_commit_sha,
        )
        if result.get("memory_commit_sha") != memory_commit_sha or not isinstance(result.get("relations"), list):
            raise MemoryReadError("relation query result is not pinned to the observed commit")
        relations = []
        for edge in result["relations"]:
            relations.append({
                "relation_id": edge.get("relation_id"),
                "record_id": edge.get("record_id"),
                "object_sha256": edge.get("object_sha256"),
                "relation_type": edge.get("relation_type"),
                "source": edge.get("source"),
                "target": edge.get("target"),
            })
    except Exception:
        print("SFRA_MEMORY_RELATION_QUERY_FAILED", file=sys.stderr)
        return 1
    report = {
        "memory_commit_sha": memory_commit_sha,
        "entity_id": args.entity_id,
        "relation_type": args.relation_type,
        "direction": args.direction,
        "match_count": len(relations),
        "relations": relations,
        "relation_qualifiers_included": False,
        "source_paths_included": False,
        "entity_content_included": False,
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _facet_assignment_review_metadata(
    item: dict,
    taxonomy: dict,
) -> dict:
    assignment = item.get("record")
    if not isinstance(assignment, dict):
        raise ValueError("facet assignment review item is malformed")
    target = assignment.get("target")
    taxonomy_ref = assignment.get("taxonomy")
    evidence = assignment.get("evidence", [])
    if not isinstance(target, dict) or not isinstance(taxonomy_ref, dict) or not isinstance(evidence, list):
        raise ValueError("facet assignment review metadata is malformed")

    assignment_id = assignment.get("assignment_id")
    object_sha256 = item.get("object_sha256")
    facet_id = assignment.get("facet_id")
    state = assignment.get("state")
    origin = assignment.get("origin")
    created_at = assignment.get("created_at")
    target_type = target.get("target_type")
    if not all(isinstance(value, str) and value for value in (
        assignment_id, object_sha256, facet_id, state, origin, created_at, target_type
    )):
        raise ValueError("facet assignment review identity is incomplete")

    facets = taxonomy.get("facets", [])
    if not isinstance(facets, list):
        raise ValueError("facet taxonomy structure is malformed")
    facet = next((value for value in facets if isinstance(value, dict) and value.get("facet_id") == facet_id), None)
    if facet is None:
        raise ValueError("facet assignment references an unknown taxonomy facet")

    value_type = facet.get("value_type")
    projected_value = None
    raw_value = assignment.get("value")
    if value_type == "controlled":
        allowed = {
            item.get("value_id")
            for item in facet.get("values", [])
            if isinstance(item, dict) and isinstance(item.get("value_id"), str)
        }
        if isinstance(raw_value, str) and raw_value in allowed:
            projected_value = raw_value
    elif isinstance(raw_value, (int, float, bool)) and not isinstance(raw_value, bool):
        projected_value = raw_value
    elif type(raw_value) is bool:
        projected_value = raw_value

    raw_target_id = target.get("target_id")
    target_id_kind = "opaque"
    safe_target_id = None
    if isinstance(raw_target_id, str):
        if raw_target_id.startswith("ent:") and len(raw_target_id) == 68:
            target_id_kind = "entity"
            safe_target_id = raw_target_id
        elif raw_target_id.startswith("rel:") and len(raw_target_id) == 68:
            target_id_kind = "relation"
            safe_target_id = raw_target_id
        elif raw_target_id.startswith("sha256:") and len(raw_target_id) == 71:
            target_id_kind = "content_addressed"
            safe_target_id = raw_target_id
        elif "/" in raw_target_id:
            target_id_kind = "path_redacted"
        elif target_type in {"node", "passage"}:
            target_id_kind = "node_id_redacted"

    content_hash = target.get("content_hash")
    source_commit_sha = target.get("source_commit_sha")
    target_metadata = {
        "target_type": target_type,
        "target_id_kind": target_id_kind,
        "target_id": safe_target_id,
        "content_hash": (
            content_hash
            if isinstance(content_hash, str)
            and len(content_hash) == 71
            and content_hash.startswith("sha256:")
            else None
        ),
        "source_commit_sha": (
            source_commit_sha
            if isinstance(source_commit_sha, str)
            and len(source_commit_sha) == 40
            and all(ch in "0123456789abcdef" for ch in source_commit_sha)
            else None
        ),
    }
    confidence = assignment.get("confidence")
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
        confidence = None
    review = assignment.get("review")
    taxonomy_result = {
        "taxonomy_id": taxonomy_ref.get("taxonomy_id"),
        "version": taxonomy_ref.get("version"),
    }
    if not isinstance(taxonomy_result["taxonomy_id"], str) or type(taxonomy_result["version"]) is not int:
        raise ValueError("facet assignment taxonomy reference is malformed")

    return {
        "assignment_id": assignment_id,
        "object_sha256": object_sha256,
        "facet_id": facet_id,
        "facet_label": facet.get("label") if isinstance(facet.get("label"), str) else None,
        "value_type": value_type,
        "value": projected_value,
        "state": state,
        "origin": origin,
        "confidence": confidence,
        "created_at": created_at,
        "taxonomy": taxonomy_result,
        "target": target_metadata,
        "evidence_count": len(evidence),
        "review_decision_present": isinstance(review, dict),
    }


def _facet_review_queue(args: argparse.Namespace) -> int:
    if type(args.limit) is not int or not 1 <= args.limit <= 5000:
        print("SFRA_MEMORY_FACET_REVIEW_QUEUE_FAILED", file=sys.stderr)
        return 1
    if (
        any(not isinstance(value, str) or not value or value != value.strip() for value in args.facet_ids)
        or len(set(args.facet_ids)) != len(args.facet_ids)
        or any(not isinstance(value, str) or not value or value != value.strip() for value in args.target_types)
        or len(set(args.target_types)) != len(args.target_types)
    ):
        print("SFRA_MEMORY_FACET_REVIEW_QUEUE_FAILED", file=sys.stderr)
        return 1

    reader, memory_commit_sha, error = _pinned_memory_reader(args)
    if error is not None:
        return error
    states = tuple(args.states or ("proposed",))
    try:
        taxonomy_result = reader.get_taxonomy_snapshot(commit_sha=memory_commit_sha)
        if taxonomy_result.get("memory_commit_sha") != memory_commit_sha:
            raise MemoryReadError("facet review queue taxonomy is not pinned to the observed commit")
        taxonomy = taxonomy_result.get("taxonomy")
        if not isinstance(taxonomy, dict):
            raise MemoryReadError("facet review queue taxonomy is malformed")
        all_items = reader.list_facet_assignments(commit_sha=memory_commit_sha)
        state_counts: dict[str, int] = {}
        for item in all_items:
            assignment = item.get("record")
            if not isinstance(assignment, dict) or not isinstance(assignment.get("state"), str):
                raise MemoryReadError("facet assignment catalogue entry is malformed")
            assignment_state = assignment["state"]
            state_counts[assignment_state] = state_counts.get(assignment_state, 0) + 1

        selected = []
        for item in all_items:
            assignment = item["record"]
            target = assignment.get("target", {})
            if assignment["state"] not in states:
                continue
            if args.facet_ids and assignment.get("facet_id") not in args.facet_ids:
                continue
            if args.target_types and target.get("target_type") not in args.target_types:
                continue
            selected.append(_facet_assignment_review_metadata(item, taxonomy))
    except Exception:
        print("SFRA_MEMORY_FACET_REVIEW_QUEUE_FAILED", file=sys.stderr)
        return 1

    report = {
        "memory_commit_sha": memory_commit_sha,
        "taxonomy": {
            "taxonomy_id": taxonomy.get("taxonomy_id"),
            "version": taxonomy.get("version"),
            "status": taxonomy.get("status"),
        },
        "state_filter": list(states),
        "facet_id_filter": list(args.facet_ids),
        "target_type_filter": list(args.target_types),
        "total_assignment_count": len(all_items),
        "state_counts": state_counts,
        "match_count": len(selected[:args.limit]),
        "total_matches": len(selected),
        "results_truncated": len(selected) > args.limit,
        "assignments": selected[:args.limit],
        "assignment_evidence_included": False,
        "source_paths_included": False,
        "node_ids_included": False,
        "stable_target_ids_included": True,
        "opaque_target_ids_included": False,
        "reviewer_details_included": False,
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0



def _is_sha256_identity(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 71
        and value.startswith("sha256:")
        and all(char in "0123456789abcdef" for char in value[7:])
    )


def _facet_review_preview(args: argparse.Namespace) -> int:
    if not _is_sha256_identity(args.assignment_id):
        print("SFRA_MEMORY_FACET_REVIEW_PREVIEW_FAILED", file=sys.stderr)
        return 1

    reader, memory_commit_sha, error = _pinned_memory_reader(args)
    if error is not None:
        return error

    try:
        taxonomy_result = reader.get_taxonomy_snapshot(commit_sha=memory_commit_sha)
        if taxonomy_result.get("memory_commit_sha") != memory_commit_sha:
            raise MemoryReadError("facet review preview taxonomy is not pinned")
        taxonomy = taxonomy_result.get("taxonomy")
        if not isinstance(taxonomy, dict):
            raise MemoryReadError("facet review preview taxonomy is malformed")

        all_items = reader.list_facet_assignments(commit_sha=memory_commit_sha)
        if not isinstance(all_items, list):
            raise MemoryReadError("facet assignment catalogue is malformed")
        matches = [
            item for item in all_items
            if isinstance(item, dict)
            and isinstance(item.get("record"), dict)
            and item["record"].get("assignment_id") == args.assignment_id
        ]
        if len(matches) != 1:
            raise MemoryReadError("requested assignment identity is missing or ambiguous")
        proposal_item = matches[0]
        proposal = proposal_item["record"]
        if proposal.get("state") != "proposed" or proposal.get("review") is not None:
            raise MemoryReadError("only an unresolved proposed assignment can be previewed")

        target = proposal.get("target")
        facet_id = proposal.get("facet_id")
        taxonomy_ref = proposal.get("taxonomy")
        if not isinstance(target, dict) or not isinstance(facet_id, str) or not isinstance(taxonomy_ref, dict):
            raise MemoryReadError("proposed assignment identity is malformed")

        related_items = [
            item for item in all_items
            if isinstance(item, dict)
            and isinstance(item.get("record"), dict)
            and item["record"].get("target") == target
            and item["record"].get("facet_id") == facet_id
            and item["record"].get("taxonomy") == taxonomy_ref
        ]
        related_metadata = []
        for item in related_items:
            record = item["record"]
            metadata = _facet_assignment_review_metadata(item, taxonomy)
            predecessor = record.get("supersedes")
            metadata["supersedes"] = predecessor if _is_sha256_identity(predecessor) else None
            related_metadata.append(metadata)

        proposal_successors = [
            item for item in all_items
            if isinstance(item, dict)
            and isinstance(item.get("record"), dict)
            and item["record"].get("supersedes") == args.assignment_id
        ]

        # These placeholders exist only in memory for contract validation. They
        # are deliberately not emitted and can never authenticate an owner.
        preview_time = "__preview_timestamp_set_by_owner_at_submission__"
        preview_actor = "__authenticated_owner_set_by_writer_at_submission__"
        candidate = {
            key: value for key, value in proposal.items()
            if key != "assignment_id"
        }
        candidate.update({
            "state": args.outcome,
            "origin": "reviewer",
            "created_at": preview_time,
            "supersedes": args.assignment_id,
            "evidence": [{
                "evidence_type": "human_review",
                "reference": "__preview_only_not_a_persisted_reference__",
            }],
            "review": {
                "reviewer": preview_actor,
                "reviewed_at": preview_time,
                "outcome": args.outcome,
            },
        })
        candidate["assignment_id"] = logical_record_id(candidate, "assignment_id")

        blockers = []
        if proposal_successors:
            blockers.append("proposal_already_has_reviewed_successor")
        try:
            validate_facet_assignment(
                candidate,
                taxonomy,
                existing_assignments=[
                    item["record"] for item in all_items
                    if isinstance(item, dict) and isinstance(item.get("record"), dict)
                ],
            )
        except FacetValidationError:
            if args.outcome == "confirmed" and taxonomy.get("status") != "active":
                blockers.append("taxonomy_not_active")
            else:
                blockers.append("candidate_assignment_validation_failed")
        try:
            validate_assignment_review_transition(
                candidate,
                [
                    item["record"] for item in all_items
                    if isinstance(item, dict) and isinstance(item.get("record"), dict)
                ],
                actor_type="user",
                actor_id=preview_actor,
                event_created_at=preview_time,
            )
        except FacetValidationError:
            blockers.append("owner_predecessor_validation_failed")
    except Exception:
        print("SFRA_MEMORY_FACET_REVIEW_PREVIEW_FAILED", file=sys.stderr)
        return 1

    proposal_metadata = _facet_assignment_review_metadata(proposal_item, taxonomy)
    related_metadata.sort(key=lambda item: (item.get("created_at") or "", item.get("assignment_id") or ""))
    blockers = list(dict.fromkeys(blockers))
    ready = not blockers
    report = {
        "status": "READY_FOR_EXPLICIT_OWNER_SUBMISSION" if ready else "BLOCKED",
        "mode": "read_only_preview",
        "memory_commit_sha": memory_commit_sha,
        "taxonomy": {
            "taxonomy_id": taxonomy.get("taxonomy_id"),
            "version": taxonomy.get("version"),
            "status": taxonomy.get("status"),
        },
        "proposal": proposal_metadata,
        "related_assignments": related_metadata[:100],
        "related_assignment_count": len(related_metadata),
        "related_assignments_truncated": len(related_metadata) > 100,
        "diff": {
            "from_state": "proposed",
            "to_state": args.outcome,
            "changed_fields": [
                "state", "origin", "created_at", "supersedes", "review", "assignment_id"
            ],
            "preserved_fields": [
                "target", "taxonomy", "facet_id", "value", "confidence"
            ],
            "supersedes": args.assignment_id,
            "reviewer_binding": "authenticated_owner_at_submission_time",
            "review_timestamp_binding": "one_timestamp_shared_by_record_review_and_event",
        },
        "validation": {
            "ready_for_explicit_owner_submission": ready,
            "blockers": blockers,
            "writer_revalidation_required": True,
            "exact_snapshot_must_still_be_current": True,
        },
        "safety": {
            "write_performed": False,
            "inbox_request_created": False,
            "review_decision_created": False,
            "assignment_evidence_included": False,
            "reviewer_identity_included": False,
            "source_paths_included": False,
            "node_ids_included": False,
            "opaque_target_ids_included": False,
            "payload_content_included": False,
            "bulk_decisions_supported": False,
        },
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "facet-review-queue":
        return _facet_review_queue(args)
    if args.command == "facet-review-preview":
        return _facet_review_preview(args)
    if args.command == "query-memory":
        return _query_memory(args)
    if args.command == "list-entities":
        return _list_entities(args)
    if args.command == "resolve-entity":
        return _resolve_entity(args)
    if args.command == "query-relations":
        return _query_relations(args)
    if args.command == "query-knowledge":
        return _query_knowledge(args)
    if args.command == "query-artifacts":
        return _query_artifacts(args)
    if args.command == "preview-artifact":
        return _preview_artifact(args)
    if args.command == "preview-batch":
        return _preview_batch(args)
    if args.command == "capture-producers":
        return _capture_producers(args)
    if args.command == "submit-bundle":
        return _submit_bundle(args)
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("SFRA_MEMORY_CONFIGURATION_ERROR", file=sys.stderr)
        return 2
    if args.repository != "yeatu/obsidianGP":
        print("SFRA_MEMORY_REPOSITORY_REJECTED", file=sys.stderr)
        return 2

    if args.command == "audit-catalogue-successor":
        if args.repository != "yeatu/obsidianGP":
            print("SFRA_MEMORY_REPOSITORY_REJECTED", file=sys.stderr)
            return 2
        try:
            from .catalogue_trust_audit import (
                build_exact_catalogue_successor_audit_evidence,
            )
            from .capture import _check_no_symlink_components

            policy = _catalogue_trust_policy_from_environment(args.repository)
            if policy is None:
                raise ValueError("successor evidence requires a complete pinned Catalogue signer policy")
            output_dir = Path(args.evidence_dir).expanduser().absolute()
            _check_no_symlink_components(output_dir)
            if (
                not output_dir.parent.exists()
                or not output_dir.parent.is_dir()
                or output_dir.parent.is_symlink()
                or output_dir.exists()
                or output_dir.is_symlink()
            ):
                raise ValueError("evidence output directory or parent is unsafe or already exists")
            port = GitHubGitDataPort(args.repository, token)
            verifier = GhAttestationVerifier(token=token)
            evidence = build_exact_catalogue_successor_audit_evidence(
                port,
                args.parent_commit_sha,
                args.commit_sha,
                family=args.family,
                inserted_digest=args.inserted_digest,
                policy=policy,
                verifier=verifier,
                parent_bundle=None,
                repository=args.repository,
                max_event_api_gets=args.max_event_api_gets,
                max_historical_api_gets=args.max_historical_api_gets,
                max_proof_api_gets=args.max_proof_api_gets,
                max_proof_tree_gets=args.max_proof_tree_gets,
                max_path_node_reads=args.max_path_node_reads,
            )
            files = {
                "parent-current.json": evidence.parent_subject.current_bytes,
                "current.json": evidence.subject.current_bytes,
                "audit-report.json": evidence.audit_report_bytes,
                "predicate.json": evidence.predicate_bytes,
            }
            _write_catalogue_audit_evidence_files(output_dir, files)
        except Exception:
            print("SFRA_MEMORY_CATALOGUE_SUCCESSOR_AUDIT_FAILED", file=sys.stderr)
            return 1
        print(json.dumps({
            "status": "VERIFIED",
            "repository": args.repository,
            "parent_memory_commit_sha": evidence.parent_subject.memory_commit_sha,
            "memory_commit_sha": evidence.subject.memory_commit_sha,
            "catalogue_current_sha256": evidence.subject.catalogue_current_sha256,
            "parent_catalogue_current_sha256": evidence.parent_subject.catalogue_current_sha256,
            "family": evidence.family,
            "inserted_digest": evidence.inserted_digest,
            "audit_profile_sha256": evidence.audit_profile.sha256,
            "audit_report_sha256": evidence.audit_report_sha256,
            "parent_attestation_bundle_sha256": evidence.parent_attestation_bundle_sha256,
            "bootstrap_attestation_bundle_sha256": evidence.bootstrap_attestation_bundle_sha256,
            "path_copy_proof_sha256": evidence.path_copy_proof_sha256,
            "event_ledger_transition_sha256": evidence.event_ledger_transition_sha256,
            "proof_api_get_attempts": evidence.proof_api_get_attempts,
            "proof_tree_get_attempts": evidence.proof_tree_get_attempts,
            "predicate_sha256": content_digest(evidence.predicate_bytes),
            "evidence_directory": str(output_dir),
            "files": sorted(files),
            "signing_performed": False,
        }, sort_keys=True))
        return 0

    if args.command == "audit-catalogue-bootstrap":
        if args.repository != "yeatu/obsidianGP":
            print("SFRA_MEMORY_REPOSITORY_REJECTED", file=sys.stderr)
            return 2
        try:
            from .catalogue_trust_audit import (
                build_exact_catalogue_bootstrap_audit_evidence,
            )
            from .capture import _check_no_symlink_components

            output_dir = Path(args.evidence_dir).expanduser().absolute()
            _check_no_symlink_components(output_dir)
            if (
                not output_dir.parent.exists()
                or not output_dir.parent.is_dir()
                or output_dir.parent.is_symlink()
                or output_dir.exists()
                or output_dir.is_symlink()
            ):
                raise ValueError("evidence output directory or parent is unsafe or already exists")
            port = GitHubGitDataPort(args.repository, token)
            evidence = build_exact_catalogue_bootstrap_audit_evidence(
                port,
                args.commit_sha,
                repository=args.repository,
                max_event_api_gets=args.max_event_api_gets,
                max_historical_api_gets=args.max_historical_api_gets,
            )
            files = {
                "current.json": evidence.subject.current_bytes,
                "audit-report.json": evidence.audit_report_bytes,
                "predicate.json": evidence.predicate_bytes,
            }
            _write_catalogue_audit_evidence_files(output_dir, files)
        except Exception:
            print("SFRA_MEMORY_CATALOGUE_BOOTSTRAP_AUDIT_FAILED", file=sys.stderr)
            return 1
        print(json.dumps({
            "status": "VERIFIED",
            "repository": args.repository,
            "memory_commit_sha": evidence.subject.memory_commit_sha,
            "catalogue_current_sha256": evidence.subject.catalogue_current_sha256,
            "subject_sha256": evidence.subject.subject_sha256,
            "audit_profile_sha256": evidence.audit_profile.sha256,
            "audit_report_sha256": evidence.audit_report_sha256,
            "historical_index_audit_sha256": evidence.historical_index_audit_sha256,
            "predicate_sha256": content_digest(evidence.predicate_bytes),
            "evidence_directory": str(output_dir),
            "files": sorted(files),
            "signing_performed": False,
        }, sort_keys=True))
        return 0

    if args.command == "audit-historical-index":
        try:
            port = GitHubGitDataPort(args.repository, token)
            report = audit_historical_index_nodes(
                port,
                args.commit_sha,
                max_api_gets=args.max_api_gets,
            )
        except (HistoricalIndexAuditError, GitDataError, OSError, ValueError) as exc:
            detail = str(exc) if isinstance(
                exc, (HistoricalIndexAuditError, GitDataError, ValueError)
            ) else "operating-system error"
            print(
                f"SFRA_MEMORY_HISTORICAL_INDEX_AUDIT_FAILED [{type(exc).__name__}]: {detail}",
                file=sys.stderr,
            )
            return 1
        print(json.dumps(asdict(report), sort_keys=True))
        return 0

    if args.command == "audit-event-ledger":
        try:
            port = GitHubGitDataPort(args.repository, token)
            report = audit_event_ledger_stream(
                port,
                args.commit_sha,
                page_size=args.page_size,
                scan_orphan_event_records=args.scan_orphan_event_records,
                scan_orphan_payload_chunks=args.scan_orphan_payload_chunks,
                scan_orphan_taxonomy_snapshots=args.scan_orphan_taxonomy_snapshots,
                scan_orphan_facet_assignment_references=args.scan_orphan_facet_assignment_references,
                scan_catalogue_objects=args.scan_catalogue_objects,
                resume_cursor=args.resume_cursor,
                phase_resume_cursor=args.phase_resume_cursor,
                max_pages=args.max_pages,
                max_work_pages=args.max_work_pages,
                max_items_per_invocation=args.max_items_per_invocation,
                max_phase_items_per_invocation=args.max_phase_items_per_invocation,
                max_api_gets=args.max_api_gets,
            )
        except (EventLedgerStreamAuditError, GitDataError, OSError, ValueError) as exc:
            detail = str(exc) if isinstance(
                exc, (EventLedgerStreamAuditError, GitDataError, ValueError)
            ) else "operating-system error"
            print(
                f"SFRA_MEMORY_EVENT_LEDGER_AUDIT_FAILED [{type(exc).__name__}]: {detail}",
                file=sys.stderr,
            )
            return 1
        print(json.dumps(asdict(report), sort_keys=True))
        return 0

    if args.command == "audit":
        try:
            port = GitHubGitDataPort(args.repository, token)
            report = MemoryAuditor(
                port,
                max_api_gets=args.max_api_gets,
            ).audit(args.commit_sha)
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
        catalogue_trust_policy = _catalogue_trust_policy_from_environment(
            args.repository
        )
        if catalogue_trust_policy is None:
            port = GitHubGitDataPort(args.repository, token)
        else:
            port = GitHubGitDataPort(
                args.repository,
                token,
                catalogue_trust_policy=catalogue_trust_policy,
            )
        store = MemoryStore(port, max_api_gets=args.max_api_gets)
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
