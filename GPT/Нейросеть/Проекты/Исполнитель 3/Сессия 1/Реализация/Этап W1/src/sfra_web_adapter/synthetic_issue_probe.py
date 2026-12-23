"""One-shot GitHub Issue round-trip through a synthetic-only SFRA runtime.

The workflow invoking this module checks out runtime packages only. This module
creates a disposable synthetic Git source and E1/E3 snapshot under RUNNER_TEMP;
it never reads the repository's ГП/ subtree or production state.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Mapping

from sfra_issue_core import IssueRecord, IssueRequestParser, IssueRequestError, IssueWorkerCore
from sfra_context_builder import ContextBuilder
from sfra_context_integrations import (
    E1DependencyResolver,
    E1SourceReader,
    E2SearchAdapter,
    ContextIntegrationPipeline,
    SearchVaultService,
    ReadSourceService,
)
from sfra_indexer import (
    index_vault,
    create_state_snapshot,
    verify_state_directory,
    read_source_scope,
    resolve_current_node,
)
from sfra_search.runtime import search_structural_database

from .event import parse_synthetic_probe_issue_event, EventRejection
from .github_api import GitHubREST
from .handler import handle_opened_event, prepare_synthetic_probe_opened_event
from .content_response import (
    project_search_result,
    project_read_source_result,
    SCHEMA_VERSION as CONTENT_RESPONSE_SCHEMA,
)
from .ports import GitHubIssueReader, GitHubCommentStatusStore

PROBE_TITLE_PREFIX = "[SFRA] [SYNTHETIC-TEST]"
PROBE_QUERY = "dragon treaty"
PROBE_READ_NODE_ID = "node_3d23649276a20f0f8b516fbffd50fc913a3de102e129c4b5c53441540eb74a4a"
PROBE_READ_CONTENT_HASH = "sha256:6fba531d2819689d7ccdce123d216b86efe1ec27e4dc17aea576dbc99ee48fc3"
PREVIOUS_PROBE_SOURCE_COMMIT_SHA = "dd9c6cbdc19073f9d12c9c5d08738e6f24672a2c"
PREVIOUS_PROBE_SNAPSHOT_ID = "dd9c6cbdc19073f9d12c9c5d08738e6f24672a2c:768827fb41158227b0bce311a7dd1b6efe33e820:sha256:aefc927ca5afe53e1e3c6fa3fb7da36764fd76c16923da3ef0255d8282fcf0be"
SYNTHETIC_REPOSITORY = "synthetic/sfra-issue-probe"
SOURCE_IDENTITY = "synthetic:sfra-issue-probe:v1"
SOURCE_PATH = "synthetic/dragon-treaty.md"
SOURCE_TEXT = (
    "# Synthetic treaty archive\n\n"
    "## Dragon treaty\n\n"
    "The dragon treaty establishes an archive limit of twelve silver tokens per request.\n"
    "The training exception allows fourteen tokens during exercise.\n"
)
SUMMARY_HEADER = "SFRA synthetic Issue probe v2"
CONTENT_HEADER = "SFRA source content v1"
SUMMARY_SCHEMA = "sfra.synthetic.issue-probe.v2"
SUMMARY_FIELDS = {
    "schema_version",
    "status",
    "issue_number",
    "request_id",
    "operation",
    "read_source_node_id",
    "read_source_expected_hash",
    "request_body_sha256",
    "worker_commit_sha",
    "workflow_run_id",
    "synthetic_source_commit_sha",
    "synthetic_snapshot_id",
    "synthetic_fixture_sha256",
    "e2_candidate_count",
    "b1_included_count",
    "target_included",
    "e1_provenance_verified",
    "production_data_accessed",
    "content_projection_items",
    "content_projection_bytes",
    "source_content_published",
}


class SyntheticProbeError(RuntimeError):
    """A safe, bounded synthetic probe failure with a non-sensitive code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _git(root: Path, *args: str) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *args],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SyntheticProbeError("synthetic_fixture_git_failed") from exc
    return completed.stdout.strip()


class _FixtureTokenCounter:
    """Deterministic, explicitly synthetic counter for this integration probe."""

    def count(self, text: str) -> int:
        return len(text.split())

    def metadata(self) -> dict[str, object]:
        return {
            "name": "synthetic-whitespace",
            "version": "1",
            "encoding": "words",
            "exact_for_encoding": True,
            "exact_for_client_model": False,
        }


class _E1PublicAPI:
    """Thin adapter over E1's public source-read APIs."""

    @staticmethod
    def resolve_current_node(database_path, node_id, *, snapshot_id):
        return resolve_current_node(database_path, node_id, snapshot_id=snapshot_id)

    @staticmethod
    def read_source_scope(
        database_path,
        vault_root,
        node_id,
        expected_hash,
        *,
        scope,
        snapshot_id,
    ):
        return read_source_scope(
            database_path,
            vault_root,
            node_id,
            expected_hash,
            scope=scope,
            snapshot_id=snapshot_id,
        )


class _CapturingSearch:
    def __init__(self, service: SearchVaultService) -> None:
        self.service = service
        self.last_result = None
        self.calls = 0

    def search(self, request):
        self.calls += 1
        self.last_result = self.service.search(request)
        return self.last_result


class _CapturingRead:
    def __init__(self, service: ReadSourceService) -> None:
        self.service = service
        self.last_result = None
        self.calls = 0

    def read(self, request):
        self.calls += 1
        self.last_result = self.service.read(request)
        return self.last_result


def validate_probe_event(payload: Mapping[str, object], *, event_name: str, action: str):
    """Validate the webhook envelope and exact, allowlisted v1 request."""
    issue_data = payload.get("issue")
    repository_data = payload.get("repository")
    if not isinstance(issue_data, Mapping) or not isinstance(repository_data, Mapping):
        raise SyntheticProbeError("invalid_event_shape")
    title = issue_data.get("title")
    if not isinstance(title, str) or not title.startswith(PROBE_TITLE_PREFIX):
        raise SyntheticProbeError("invalid_probe_title")
    event = parse_synthetic_probe_issue_event(payload, event_name=event_name, action=action)
    issue_user = issue_data.get("user")
    if not isinstance(issue_user, Mapping):
        raise SyntheticProbeError("invalid_issue_author")
    record = IssueRecord(
        number=event.issue_number,
        title=title,
        repository_full_name=str(repository_data.get("full_name", "")),
        author_login=str(issue_user.get("login", "")),
        body=issue_data.get("body"),
        is_pull_request="pull_request" in issue_data,
    )
    try:
        parsed = IssueRequestParser().parse(record)
    except IssueRequestError as exc:
        raise SyntheticProbeError("invalid_probe_request") from exc

    if parsed.snapshot_schema_version is not None:
        raise SyntheticProbeError("probe_request_not_allowlisted")
    payload_fields = set(dict(parsed.payload))
    if parsed.operation == "search_vault":
        allowed = (
            payload_fields == {"query", "budget_tokens"}
            and parsed.payload.get("query") == PROBE_QUERY
            and parsed.payload.get("budget_tokens") == 1200
        )
    elif parsed.operation == "read_source":
        allowed = (
            payload_fields == {"node_id", "expected_hash", "scope", "budget_tokens"}
            and parsed.payload.get("node_id") == PROBE_READ_NODE_ID
            and parsed.payload.get("expected_hash") == PROBE_READ_CONTENT_HASH
            and parsed.payload.get("scope") == "node"
            and parsed.payload.get("budget_tokens") == 1200
        )
    else:
        allowed = False
    if not allowed:
        raise SyntheticProbeError("probe_request_not_allowlisted")
    return event, parsed


def _build_synthetic_snapshot(workspace: Path, run_id: str):
    """Build an E1 index and E3-pinned SnapshotRef from synthetic-only bytes."""
    source_git = workspace / "synthetic-source"
    source_root = source_git / "vault"
    index_root = workspace / "e1-index"
    sidecar_root = workspace / "e3-sidecar"
    source_file = source_root / "synthetic" / "dragon-treaty.md"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(SOURCE_TEXT, encoding="utf-8", newline="")

    _git_init = subprocess.run(
        ["git", "init", "--initial-branch=fixture", str(source_git)],
        check=True,
        capture_output=True,
        text=True,
    )
    _git(source_git, "config", "user.name", "SFRA synthetic fixture")
    _git(source_git, "config", "user.email", "sfra-synthetic@localhost")
    _git(source_git, "add", "--", "vault/synthetic/dragon-treaty.md")
    _git(source_git, "commit", "--no-gpg-sign", "-m", "Create synthetic SFRA probe source")
    source_sha = _git(source_git, "rev-parse", "HEAD")

    indexed = index_vault(
        source_root,
        index_root,
        node_id_strategy="source-address-v1",
        source_identity=SOURCE_IDENTITY,
    )
    create_state_snapshot(
        indexed.database_path,
        sidecar_root,
        source_repository=SYNTHETIC_REPOSITORY,
        vault_ref="fixture",
        vault_commit_sha=source_sha,
        workflow_run_id=run_id,
        node_id_strategy="source-address-v1",
        node_id_source_identity=SOURCE_IDENTITY,
    )
    subprocess.run(
        ["git", "init", "--initial-branch=sfra-state", str(sidecar_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    _git(sidecar_root, "config", "user.name", "SFRA synthetic sidecar")
    _git(sidecar_root, "config", "user.email", "sfra-sidecar@localhost")
    _git(sidecar_root, "add", "--", "state/manifest.json", "state/structure.sqlite3")
    staged = set(_git(sidecar_root, "diff", "--cached", "--name-only").splitlines())
    if staged != {"state/manifest.json", "state/structure.sqlite3"}:
        raise SyntheticProbeError("unexpected_sidecar_file_set")
    _git(sidecar_root, "commit", "--no-gpg-sign", "-m", "Create disposable synthetic E1 state")

    from sfra_context_integrations import bind_pinned_snapshot

    snapshot = bind_pinned_snapshot(
        sidecar_root=sidecar_root,
        vault_git_root=source_git,
        vault_root=source_root,
        state_verifier=verify_state_directory,
        expected_repository=SYNTHETIC_REPOSITORY,
        expected_sidecar_branch="sfra-state",
    )
    snapshot.verify_current()
    if (
        snapshot.ref.vault_commit_sha != source_sha
        or snapshot.manifest.get("node_id_source_identity") != SOURCE_IDENTITY
        or snapshot.manifest.get("source_repository") != SYNTHETIC_REPOSITORY
    ):
        raise SyntheticProbeError("synthetic_snapshot_identity_mismatch")
    if _git(source_git, "status", "--porcelain", "--untracked-files=all"):
        raise SyntheticProbeError("synthetic_source_checkout_dirty")
    if _git(sidecar_root, "status", "--porcelain", "--untracked-files=all"):
        raise SyntheticProbeError("synthetic_sidecar_checkout_dirty")

    fixture_hash = "sha256:" + hashlib.sha256(source_file.read_bytes()).hexdigest()
    return snapshot, source_git, source_root, sidecar_root, fixture_hash


def _build_pipeline(snapshot):
    counter = _FixtureTokenCounter()
    source_reader = E1SourceReader(_E1PublicAPI(), snapshot, counter)
    search_adapter = E2SearchAdapter(
        snapshot,
        source_reader,
        search_call=search_structural_database,
        search_limit=20,
    )
    pipeline = ContextIntegrationPipeline(
        pinned_snapshot=snapshot,
        search_adapter=search_adapter,
        context_builder=ContextBuilder(counter),
        source_reader=source_reader,
        dependency_resolver=E1DependencyResolver(source_reader),
    )
    search_capture = _CapturingSearch(SearchVaultService(pipeline))
    read_capture = _CapturingRead(ReadSourceService(source_reader))
    return search_capture, read_capture


def _render_summary(report: Mapping[str, object]) -> str:
    if set(report) != SUMMARY_FIELDS:
        raise SyntheticProbeError("summary_fields_not_allowlisted")
    if report.get("schema_version") != SUMMARY_SCHEMA or report.get("status") != "SUCCESS":
        raise SyntheticProbeError("summary_schema_invalid")
    encoded = json.dumps(dict(report), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    body = SUMMARY_HEADER + "\n\n\x60\x60\x60json\n" + encoded + "\n\x60\x60\x60"
    if len(body.encode("utf-8")) > 8 * 1024:
        raise SyntheticProbeError("summary_exceeds_limit")
    return body


def _verified_summary_comment(comments: list[dict[str, object]], expected_body: str) -> bool:
    for item in comments:
        if item.get("body") != expected_body:
            continue
        user = item.get("user")
        return (
            isinstance(user, Mapping)
            and user.get("login") == "github-actions[bot]"
            and user.get("type") == "Bot"
            and user.get("id") == 41898282
        )
    return False



def _validate_source_content_comment(
    comment: Mapping[str, object],
    *,
    expected_snapshot_id: str,
    expected_source_commit_sha: str,
    expected_operation: str = "search_vault",
    expected_node_id: str | None = None,
    expected_content_hash: str | None = None,
) -> dict[str, object]:
    """Validate one authenticated, snapshot-bound W1 source-content block."""
    if expected_operation not in {"search_vault", "read_source"}:
        raise SyntheticProbeError("content_projection_operation_unsupported")
    user = comment.get("user")
    body = comment.get("body")
    if not isinstance(user, Mapping) or (
        user.get("login") != "github-actions[bot]"
        or user.get("type") != "Bot"
        or user.get("id") != 41898282
    ):
        raise SyntheticProbeError("content_comment_bot_identity_mismatch")
    if not isinstance(body, str):
        raise SyntheticProbeError("content_comment_body_invalid")
    marker = "\n\n" + CONTENT_HEADER + "\n\n\x60\x60\x60json\n"
    if body.count(marker) != 1:
        raise SyntheticProbeError("content_projection_block_missing_or_ambiguous")
    before, after = body.split(marker, 1)
    closing = "\n" + chr(96) * 3
    projection_parts = after.split(closing, 1)
    if len(projection_parts) != 2 or projection_parts[1]:
        raise SyntheticProbeError("content_projection_trailing_text")
    encoded = projection_parts[0]
    try:
        projection = json.loads(encoded)
    except json.JSONDecodeError as exc:
        raise SyntheticProbeError("content_projection_json_invalid") from exc

    expected_fields = {
        "schema_version", "operation", "snapshot_id", "source_revision",
        "business_status", "content_status", "counts", "items",
    }
    expected_business_status = "complete" if expected_operation == "search_vault" else "ok"
    if not isinstance(projection, Mapping) or set(projection) != expected_fields:
        raise SyntheticProbeError("content_projection_envelope_invalid")
    if (
        projection.get("schema_version") != CONTENT_RESPONSE_SCHEMA
        or projection.get("operation") != expected_operation
        or projection.get("snapshot_id") != expected_snapshot_id
        or projection.get("source_revision") != {
            "kind": "git_commit", "commit_sha": expected_source_commit_sha
        }
        or projection.get("business_status") != expected_business_status
        or projection.get("content_status") != "included"
    ):
        raise SyntheticProbeError("content_projection_snapshot_or_status_mismatch")

    counts = projection.get("counts")
    items = projection.get("items")
    if (
        not isinstance(counts, Mapping)
        or set(counts) != {"items", "deferred", "content_bytes"}
        or not isinstance(items, list)
        or counts.get("items") != len(items)
        or not 1 <= len(items) <= 12
        or type(counts.get("deferred")) is not int
        or counts["deferred"] < 0
        or type(counts.get("content_bytes")) is not int
    ):
        raise SyntheticProbeError("content_projection_counts_invalid")

    seen: set[str] = set()
    total_bytes = 0
    target_found = False
    search_item_fields = {
        "node_id", "source_path", "heading_path", "line_start", "line_end",
        "content_hash", "document_hash", "index_generation", "role",
        "inclusion_reason", "is_required_dependency", "raw_text",
    }
    read_item_fields = {
        "node_id", "source_path", "heading_path", "line_start", "line_end",
        "content_hash", "document_hash", "index_generation", "role", "raw_text",
    }
    expected_item_fields = search_item_fields if expected_operation == "search_vault" else read_item_fields
    expected_role = "included" if expected_operation == "search_vault" else "target"
    for item in items:
        if not isinstance(item, Mapping) or set(item) != expected_item_fields:
            raise SyntheticProbeError("content_projection_item_invalid")
        node_id = item.get("node_id")
        source_path = item.get("source_path")
        raw_text = item.get("raw_text")
        digest = item.get("content_hash")
        line_start = item.get("line_start")
        line_end = item.get("line_end")
        if (
            not isinstance(node_id, str)
            or not node_id
            or node_id in seen
            or source_path != SOURCE_PATH
            or item.get("role") != expected_role
            or not isinstance(raw_text, str)
            or not isinstance(digest, str)
            or "sha256:" + hashlib.sha256(raw_text.encode("utf-8")).hexdigest() != digest
            or type(line_start) is not int
            or line_start < 1
            or type(line_end) is not int
            or line_end < line_start
        ):
            raise SyntheticProbeError("content_projection_item_provenance_invalid")
        if expected_operation == "read_source" and (
            node_id != expected_node_id or digest != expected_content_hash
        ):
            raise SyntheticProbeError("content_projection_read_target_mismatch")
        if expected_operation == "read_source" and (
            line_start != 5 or line_end != 6
        ):
            raise SyntheticProbeError("content_projection_read_span_mismatch")
        if expected_operation == "search_vault":
            required_dependency = item.get("is_required_dependency")
            inclusion_reason = item.get("inclusion_reason")
            if not isinstance(inclusion_reason, str) or not inclusion_reason:
                raise SyntheticProbeError("content_projection_item_provenance_invalid")
            if type(required_dependency) is not bool:
                raise SyntheticProbeError("content_projection_item_provenance_invalid")
        size = len(raw_text.encode("utf-8"))
        if size > 24 * 1024:
            raise SyntheticProbeError("content_projection_item_exceeds_limit")
        seen.add(node_id)
        total_bytes += size
        if expected_operation == "search_vault":
            target_found = target_found or (
                "dragon treaty" in raw_text.lower()
                or SOURCE_TEXT == raw_text
            )
        else:
            target_found = target_found or (
                node_id == expected_node_id
                and digest == expected_content_hash
                and "The dragon treaty establishes" in raw_text
            )

    if (
        total_bytes > 36 * 1024
        or total_bytes != counts.get("content_bytes")
        or len(encoded.encode("utf-8")) > 48 * 1024
        or not target_found
    ):
        raise SyntheticProbeError("content_projection_budget_or_target_invalid")
    if any(item["raw_text"] in before for item in items):
        raise SyntheticProbeError("source_text_leaked_outside_content_block")
    return {
        "operation": expected_operation,
        "items": len(items),
        "content_bytes": total_bytes,
        "snapshot_id": expected_snapshot_id,
        "target_present": target_found,
        "node_ids": sorted(seen),
    }


def _verified_source_content_comment(
    comments: list[dict[str, object]],
    *,
    expected_snapshot_id: str,
    expected_source_commit_sha: str,
    expected_operation: str = "search_vault",
    expected_node_id: str | None = None,
    expected_content_hash: str | None = None,
) -> dict[str, object]:
    matches = []
    for comment in comments:
        body = comment.get("body")
        if isinstance(body, str) and ("\n\n" + CONTENT_HEADER + "\n\n") in body:
            matches.append(comment)
    if len(matches) != 1:
        raise SyntheticProbeError("content_comment_count_mismatch")
    return _validate_source_content_comment(
        matches[0],
        expected_snapshot_id=expected_snapshot_id,
        expected_source_commit_sha=expected_source_commit_sha,
        expected_operation=expected_operation,
        expected_node_id=expected_node_id,
        expected_content_hash=expected_content_hash,
    )


def run_probe(environ: Mapping[str, str]) -> dict[str, object]:
    required = (
        "GITHUB_TOKEN",
        "GITHUB_REPOSITORY",
        "GITHUB_EVENT_NAME",
        "GITHUB_EVENT_ACTION",
        "GITHUB_EVENT_PATH",
        "GITHUB_SHA",
        "GITHUB_RUN_ID",
        "RUNNER_TEMP",
    )
    if any(not isinstance(environ.get(key), str) or not environ[key].strip() for key in required):
        raise SyntheticProbeError("missing_actions_context")
    if environ["GITHUB_REPOSITORY"] != "yeatu/obsidianGP":
        raise SyntheticProbeError("wrong_repository")
    if environ["GITHUB_EVENT_NAME"] != "issues" or environ["GITHUB_EVENT_ACTION"] != "opened":
        raise SyntheticProbeError("unsupported_event")
    worker_sha = environ["GITHUB_SHA"]
    if len(worker_sha) != 40 or any(char not in "0123456789abcdef" for char in worker_sha):
        raise SyntheticProbeError("invalid_worker_sha")

    event_path = Path(environ["GITHUB_EVENT_PATH"])
    if event_path.is_symlink() or not event_path.is_file() or event_path.stat().st_size > 256 * 1024:
        raise SyntheticProbeError("invalid_event_file")
    try:
        payload = json.loads(event_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SyntheticProbeError("invalid_event_file") from exc
    if not isinstance(payload, Mapping):
        raise SyntheticProbeError("invalid_event_shape")

    opened, parsed = validate_probe_event(
        payload,
        event_name=environ["GITHUB_EVENT_NAME"],
        action=environ["GITHUB_EVENT_ACTION"],
    )
    client = GitHubREST(token=environ["GITHUB_TOKEN"], repository="yeatu/obsidianGP")
    issue_number = opened.issue_number
    request_digest = "sha256:" + opened.body_sha256
    run_id = environ["GITHUB_RUN_ID"]

    # An already-completed retry is accepted only when the same authenticated bot
    # summary is present and bound to this exact request-body digest.
    existing = client.list_comments(issue_number)
    for item in existing:
        body = item.get("body")
        user = item.get("user")
        if (
            isinstance(body, str)
            and body.startswith(SUMMARY_HEADER + "\n")
            and isinstance(user, Mapping)
            and user.get("login") == "github-actions[bot]"
            and user.get("id") == 41898282
        ):
            try:
                encoded = body.split("\n\n\x60\x60\x60json\n", 1)[1].split("\n\x60\x60\x60", 1)[0]
                previous = json.loads(encoded)
            except (IndexError, json.JSONDecodeError):
                continue
            if (
                isinstance(previous, Mapping)
                and previous.get("request_body_sha256") == request_digest
                and previous.get("issue_number") == issue_number
                and previous.get("status") == "SUCCESS"
                and previous.get("operation") == parsed.operation
                and previous.get("read_source_node_id") == parsed.payload.get("node_id")
                and previous.get("read_source_expected_hash") == parsed.payload.get("expected_hash")
                and previous.get("source_content_published") is True
                and type(previous.get("content_projection_items")) is int
                and previous.get("content_projection_items", 0) >= 1
                and isinstance(previous.get("synthetic_snapshot_id"), str)
                and isinstance(previous.get("synthetic_source_commit_sha"), str)
            ):
                try:
                    existing_projection = _verified_source_content_comment(
                        existing,
                        expected_snapshot_id=previous["synthetic_snapshot_id"],
                        expected_source_commit_sha=previous["synthetic_source_commit_sha"],
                        expected_operation=parsed.operation,
                        expected_node_id=parsed.payload.get("node_id"),
                        expected_content_hash=parsed.payload.get("expected_hash"),
                    )
                except SyntheticProbeError:
                    continue
                if existing_projection.get("items") == previous.get("content_projection_items"):
                    print("SFRA_SYNTHETIC_PROBE=ALREADY_COMPLETED")
                    return dict(previous)

    with tempfile.TemporaryDirectory(
        prefix="sfra-synthetic-issue-probe-",
        dir=environ["RUNNER_TEMP"],
    ) as temp_name:
        workspace = Path(temp_name)
        snapshot, source_git, source_root, sidecar_root, fixture_hash = _build_synthetic_snapshot(
            workspace, run_id
        )
        if parsed.operation == "read_source" and (
            snapshot.ref.vault_commit_sha == PREVIOUS_PROBE_SOURCE_COMMIT_SHA
            or snapshot.ref.snapshot_id == PREVIOUS_PROBE_SNAPSHOT_ID
        ):
            raise SyntheticProbeError("read_source_snapshot_was_not_fresh")
        search_capture, read_capture = _build_pipeline(snapshot)
        issue_reader = GitHubIssueReader(client)
        status_store = GitHubCommentStatusStore(client)
        worker = IssueWorkerCore(
            issue_reader=issue_reader,
            status_store=status_store,
            search_application=search_capture,
            read_source_application=read_capture,
        )

        def response_projection(operation: str):
            if operation == "search_vault" and search_capture.last_result is not None:
                return project_search_result(search_capture.last_result)
            if operation == "read_source" and read_capture.last_result is not None:
                return project_read_source_result(read_capture.last_result)
            raise SyntheticProbeError("unsupported_content_projection_operation")

        prepared = prepare_synthetic_probe_opened_event(
            payload,
            event_name="issues",
            action="opened",
            comments=client,
        )
        outcome = handle_opened_event(
            payload,
            event_name="issues",
            action="opened",
            comments=client,
            worker=worker,
            snapshot=snapshot.ref,
            worker_commit_sha=worker_sha,
            response_projection=response_projection,
            content_snapshot=snapshot,
            prepared=prepared,
        )
        snapshot.verify_current()
        if outcome != "COMPLETED":
            raise SyntheticProbeError("w1_handler_did_not_complete")

        candidates = ()
        included_ids: set[str] = set()
        e2_candidate_count = 0
        b1_included_count = 0
        read_source_node_id: str | None = None
        read_source_expected_hash: str | None = None
        published_source_texts: list[str] = []
        if parsed.operation == "search_vault":
            if search_capture.calls != 1 or search_capture.last_result is None:
                raise SyntheticProbeError("e2_search_not_executed")
            if read_capture.calls != 0:
                raise SyntheticProbeError("unexpected_read_source_call")
            result = search_capture.last_result
            if result.snapshot != snapshot.ref:
                raise SyntheticProbeError("search_snapshot_mismatch")
            candidates = tuple(result.search.batch.candidates)
            if not candidates:
                raise SyntheticProbeError("e2_returned_no_candidates")
            for candidate in candidates:
                if (
                    not candidate.source_path.startswith("synthetic/")
                    or not isinstance(candidate.raw_text, str)
                    or "sha256:" + hashlib.sha256(candidate.raw_text.encode("utf-8")).hexdigest()
                    != candidate.content_hash
                ):
                    raise SyntheticProbeError("e1_provenance_verification_failed")
            included = result.context_pack.get("Included", [])
            included_ids = {
                item.get("node_id")
                for item in included
                if isinstance(item, Mapping)
            }
            target_included = any(
                item.source_path == SOURCE_PATH and item.node_id in included_ids
                for item in candidates
            )
            if not target_included:
                raise SyntheticProbeError("b1_did_not_include_synthetic_target")
            e2_candidate_count = len(candidates)
            b1_included_count = len(included_ids)
            expected_content_items = len(included_ids)
            published_source_texts = [
                item.raw_text for item in candidates
                if item.node_id in included_ids and isinstance(item.raw_text, str)
            ]
        else:
            if search_capture.calls != 0:
                raise SyntheticProbeError("unexpected_e2_search_call")
            if read_capture.calls != 1 or read_capture.last_result is None:
                raise SyntheticProbeError("e1_read_source_not_executed")
            result = read_capture.last_result
            if (
                result.status != "ok"
                or result.snapshot != snapshot.ref
                or result.request.node_id != PROBE_READ_NODE_ID
                or result.request.expected_hash != PROBE_READ_CONTENT_HASH
                or result.request.scope != "node"
                or len(result.fragments) != 1
            ):
                raise SyntheticProbeError("e1_read_source_result_mismatch")
            fragment = result.fragments[0]
            if (
                fragment.role != "target"
                or fragment.node_id != PROBE_READ_NODE_ID
                or fragment.source_path != SOURCE_PATH
                or fragment.content_hash != PROBE_READ_CONTENT_HASH
                or not isinstance(fragment.attributes, Mapping)
                or fragment.attributes.get("line_start") != 5
                or fragment.attributes.get("line_end") != 6
                or not isinstance(fragment.raw_text, str)
                or "sha256:" + hashlib.sha256(fragment.raw_text.encode("utf-8")).hexdigest()
                != PROBE_READ_CONTENT_HASH
                or "The dragon treaty establishes" not in fragment.raw_text
            ):
                raise SyntheticProbeError("e1_read_source_provenance_verification_failed")
            read_source_node_id = PROBE_READ_NODE_ID
            read_source_expected_hash = PROBE_READ_CONTENT_HASH
            target_included = True
            expected_content_items = 1
            published_source_texts = [fragment.raw_text]

        snapshot.verify_current()
        if _git(source_git, "status", "--porcelain", "--untracked-files=all"):
            raise SyntheticProbeError("synthetic_source_checkout_changed")
        if _git(sidecar_root, "status", "--porcelain", "--untracked-files=all"):
            raise SyntheticProbeError("synthetic_sidecar_checkout_changed")

        status = status_store.get_status(issue_number)
        if status is None:
            raise SyntheticProbeError("w1_transport_status_missing")
        status_mapping = status.to_mapping()
        if (
            status_mapping.get("transport_status") != "COMPLETED"
            or status_mapping.get("operation") != parsed.operation
            or status_mapping.get("request_id") != parsed.request_id
            or status_mapping.get("request_body_sha256") != request_digest
            or status_mapping.get("worker_commit_sha") != worker_sha
        ):
            raise SyntheticProbeError("w1_transport_status_mismatch")

        # Source text may appear only inside the dedicated W1 content projection.
        comments_before_summary = client.list_comments(issue_number)
        content_projection = _verified_source_content_comment(
            comments_before_summary,
            expected_snapshot_id=snapshot.ref.snapshot_id,
            expected_source_commit_sha=snapshot.ref.vault_commit_sha,
            expected_operation=parsed.operation,
            expected_node_id=read_source_node_id,
            expected_content_hash=read_source_expected_hash,
        )
        for item in comments_before_summary:
            comment_body = item.get("body")
            if not isinstance(comment_body, str):
                continue
            if str(source_root) in comment_body or str(sidecar_root) in comment_body:
                raise SyntheticProbeError("temporary_path_leaked_to_issue_comment")
            if SUMMARY_HEADER in comment_body and any(
                raw_text and raw_text in comment_body for raw_text in published_source_texts
            ):
                raise SyntheticProbeError("source_text_leaked_into_summary")
        if content_projection.get("items") != expected_content_items:
            raise SyntheticProbeError("content_projection_item_count_mismatch")
        expected_projection_node_ids = (
            [item.node_id for item in candidates if item.node_id in included_ids]
            if parsed.operation == "search_vault" else [PROBE_READ_NODE_ID]
        )
        if content_projection.get("node_ids") != sorted(expected_projection_node_ids):
            raise SyntheticProbeError("content_projection_node_inventory_mismatch")

        report = {
            "schema_version": SUMMARY_SCHEMA,
            "status": "SUCCESS",
            "issue_number": issue_number,
            "request_id": parsed.request_id,
            "operation": parsed.operation,
            "read_source_node_id": read_source_node_id,
            "read_source_expected_hash": read_source_expected_hash,
            "request_body_sha256": request_digest,
            "worker_commit_sha": worker_sha,
            "workflow_run_id": run_id,
            "synthetic_source_commit_sha": snapshot.ref.vault_commit_sha,
            "synthetic_snapshot_id": snapshot.ref.snapshot_id,
            "synthetic_fixture_sha256": fixture_hash,
            "e2_candidate_count": e2_candidate_count,
            "b1_included_count": b1_included_count,
            "target_included": target_included,
            "e1_provenance_verified": True,
            "production_data_accessed": False,
            "content_projection_items": content_projection["items"],
            "content_projection_bytes": content_projection["content_bytes"],
            "source_content_published": True,
        }
        summary = _render_summary(report)
        client.create_comment(issue_number, summary)
        comments_after_summary = client.list_comments(issue_number)
        if not _verified_summary_comment(comments_after_summary, summary):
            raise SyntheticProbeError("summary_comment_readback_failed")
        if _verified_source_content_comment(
            comments_after_summary,
            expected_snapshot_id=snapshot.ref.snapshot_id,
            expected_source_commit_sha=snapshot.ref.vault_commit_sha,
            expected_operation=parsed.operation,
            expected_node_id=read_source_node_id,
            expected_content_hash=read_source_expected_hash,
        ) != content_projection:
            raise SyntheticProbeError("content_projection_readback_changed")

        snapshot.verify_current()
        final = dict(report)
        print("SFRA_SYNTHETIC_PROBE=SUCCESS")
        print("SFRA_SYNTHETIC_PROBE_ISSUE=" + str(issue_number))
        print("SFRA_SYNTHETIC_PROBE_OPERATION=" + parsed.operation)
        print("SFRA_SYNTHETIC_PROBE_REQUEST_SHA256=" + request_digest)
        print("SFRA_SYNTHETIC_PROBE_CANDIDATES=" + str(e2_candidate_count))
        print("SFRA_SYNTHETIC_PROBE_INCLUDED=" + str(b1_included_count))
        print("SFRA_SYNTHETIC_PROBE_CONTENT_ITEMS=" + str(content_projection["items"]))
        return final


def main() -> int:
    try:
        run_probe(os.environ)
    except SyntheticProbeError as exc:
        # The exception carries only a fixed, non-sensitive code.
        print("SFRA_SYNTHETIC_PROBE=FAILED")
        print("SFRA_SYNTHETIC_PROBE_CODE=" + exc.code)
        return 1
    except Exception:
        # Do not print API bodies, source text, paths, tokens or exception messages.
        print("SFRA_SYNTHETIC_PROBE=FAILED")
        print("SFRA_SYNTHETIC_PROBE_CODE=unexpected_internal_error")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
