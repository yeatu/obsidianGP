from __future__ import annotations

import argparse
import gc
import hashlib
from html.parser import HTMLParser
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
import uuid
from types import SimpleNamespace


class PilotFailure(RuntimeError):
    pass


# These identifiers are deliberately coarse and fixed. Failure reports must
# never serialize exception messages, paths, headings, queries or source text.
_DIAGNOSTIC_STAGE_CODES = frozenset({
    "startup",
    "source_preflight",
    "source_inventory",
    "identity_scan",
    "snapshot_build_a",
    "snapshot_build_b",
    "recovery_workspace_cleanup",
    "recovery_snapshot_build",
    "inventory_validation",
    "source_identity_validation",
    "runtime_initialization",
    "w1_execution",
    "w1_case",
    "final_validation",
    "report_projection",
})
_DIAGNOSTIC_PHASE_CODES = frozenset({
    "search_call",
    "search_result_validation",
    "structured_filters",
    "candidate_selection",
    "candidate_path_missing",
    "candidate_heading_missing",
    "candidate_body_missing",
    "e1_resolve",
    "e1_document_read",
    "independent_identity",
    "b1_w1_identity",
    "semantic_body",
    "w1_read_call",
    "w1_read_provenance",
    "final_provenance",
})
_PILOT_DIAGNOSTIC_STAGE = "startup"
_PILOT_DIAGNOSTIC_CASE_INDEX = None
_PILOT_DIAGNOSTIC_PHASE = None
_PILOT_DIAGNOSTIC_CANDIDATE_COUNTS = None
_DIAGNOSTIC_CANDIDATE_COUNT_FIELDS = frozenset({
    "candidate_count",
    "path_match_count",
    "heading_match_count",
    "body_match_count",
    "raw_text_present_count",
})


def set_pilot_diagnostic_context(stage_code: str, case_index=None) -> None:
    """Set a privacy-safe diagnostic stage and optional neutral W1 case number."""
    global _PILOT_DIAGNOSTIC_STAGE, _PILOT_DIAGNOSTIC_CASE_INDEX
    global _PILOT_DIAGNOSTIC_PHASE, _PILOT_DIAGNOSTIC_CANDIDATE_COUNTS
    if type(stage_code) is not str or stage_code not in _DIAGNOSTIC_STAGE_CODES:
        raise ValueError("unknown pilot diagnostic stage")
    if case_index is not None:
        if (
            stage_code != "w1_case"
            or type(case_index) is not int
            or not 1 <= case_index <= 99
        ):
            raise ValueError("invalid pilot diagnostic case index")
    _PILOT_DIAGNOSTIC_STAGE = stage_code
    _PILOT_DIAGNOSTIC_CASE_INDEX = case_index
    _PILOT_DIAGNOSTIC_PHASE = None
    _PILOT_DIAGNOSTIC_CANDIDATE_COUNTS = None


def set_pilot_candidate_counts(counts: dict) -> None:
    """Store only bounded aggregate candidate counts; never source-derived values."""
    global _PILOT_DIAGNOSTIC_CANDIDATE_COUNTS
    if _PILOT_DIAGNOSTIC_STAGE != "w1_case" or _PILOT_DIAGNOSTIC_CASE_INDEX is None:
        return
    if (
        type(counts) is not dict
        or set(counts) != _DIAGNOSTIC_CANDIDATE_COUNT_FIELDS | {"term_match_counts"}
    ):
        raise ValueError("invalid pilot candidate diagnostic counts")
    clean = {}
    for key in _DIAGNOSTIC_CANDIDATE_COUNT_FIELDS:
        value = counts[key]
        if type(value) is not int or not 0 <= value <= 500:
            raise ValueError("invalid pilot candidate diagnostic counts")
        clean[key] = value
    term_counts = counts["term_match_counts"]
    if (
        type(term_counts) is not list
        or len(term_counts) > 8
        or any(type(value) is not int or not 0 <= value <= 500 for value in term_counts)
    ):
        raise ValueError("invalid pilot candidate diagnostic term counts")
    clean["term_match_counts"] = list(term_counts)
    _PILOT_DIAGNOSTIC_CANDIDATE_COUNTS = clean


def set_pilot_diagnostic_phase(phase_code: str) -> None:
    """Set a fixed, privacy-safe substage only while one W1 case is executing."""
    global _PILOT_DIAGNOSTIC_PHASE
    if (
        _PILOT_DIAGNOSTIC_STAGE != "w1_case"
        or _PILOT_DIAGNOSTIC_CASE_INDEX is None
        or type(phase_code) is not str
        or phase_code not in _DIAGNOSTIC_PHASE_CODES
    ):
        raise ValueError("unknown pilot diagnostic phase")
    _PILOT_DIAGNOSTIC_PHASE = phase_code


def format_failure_report(exc: Exception) -> str:
    """Emit only fixed error/stage codes; never serialize exception or cause details."""
    if isinstance(exc, PilotFailure):
        error_code = "PILOT_VALIDATION_FAILED"
    elif isinstance(exc, sqlite3.Error):
        error_code = "DATABASE_ERROR"
    elif isinstance(exc, OSError):
        error_code = "FILESYSTEM_ERROR"
    elif isinstance(exc, (AttributeError, KeyError, TypeError, ValueError)):
        error_code = "INVALID_RUNTIME_INPUT"
    else:
        error_code = "UNEXPECTED_RUNTIME_ERROR"
    report = {
        "status": "failed",
        "error_code": error_code,
        "stage": _PILOT_DIAGNOSTIC_STAGE,
    }
    if (
        _PILOT_DIAGNOSTIC_STAGE == "w1_case"
        and _PILOT_DIAGNOSTIC_CASE_INDEX is not None
    ):
        report["case"] = "case-" + str(_PILOT_DIAGNOSTIC_CASE_INDEX).zfill(2)
        if _PILOT_DIAGNOSTIC_PHASE is not None:
            report["phase"] = _PILOT_DIAGNOSTIC_PHASE
        if _PILOT_DIAGNOSTIC_CANDIDATE_COUNTS is not None:
            report["candidate_counts"] = _PILOT_DIAGNOSTIC_CANDIDATE_COUNTS
    return json.dumps(report, ensure_ascii=False)


_HASH_READ_CHUNK_BYTES = 1024 * 1024


def sha256_file_streaming(path: Path) -> str:
    """Hash a local snapshot file in fixed-size reads, never materializing it."""
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            while True:
                chunk = handle.read(_HASH_READ_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        raise PilotFailure("temporary snapshot database cannot be hashed safely") from None
    return "sha256:" + digest.hexdigest()


_FULL_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
_MAX_SOURCE_TREE_ENTRIES = 500_000
_MAX_MARKDOWN_DOCUMENTS = 100_000
_MAX_MARKDOWN_DOCUMENT_BYTES = 32 * 1024 * 1024
_MAX_TOTAL_MARKDOWN_BYTES = 2 * 1024 * 1024 * 1024
_MAX_MARKDOWN_LINES_PER_DOCUMENT = 100_000
_MAX_NODES_PER_DOCUMENT = 100_000
_MAX_SOURCE_PATH_BYTES = 4096
_MAX_COLLIDING_DOCUMENT_SAMPLES = 512
_PILOT_TASK_MARKERS = (
    "- [ ] ",
    "- [x] ",
    "- [X] ",
    "* [ ] ",
    "* [x] ",
    "TODO:",
    "FIXME:",
    "TODO —",
    "FIXME —",
)




def resolve_path_without_symlinks(path: Path, label: str) -> Path:
    """Reject symlinks in the supplied path before resolving it canonically."""
    try:
        supplied = Path(path).expanduser()
        if ".." in supplied.parts:
            raise PilotFailure(f"{label} path contains a parent traversal component")
        candidate = supplied.absolute()
        for component in (candidate, *candidate.parents):
            if component.is_symlink():
                raise PilotFailure(f"{label} path contains a symbolic link")
        return candidate.resolve(strict=True)
    except PilotFailure:
        raise
    except (OSError, RuntimeError, ValueError):
        raise PilotFailure(f"{label} path cannot be resolved safely") from None


def validate_full_commit_sha(value: str, label: str) -> str:
    if not isinstance(value, str) or _FULL_COMMIT_SHA_RE.fullmatch(value) is None:
        raise PilotFailure(f"{label} must be a full lowercase 40-character commit SHA")
    return value


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


def sha256_text(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _has_windows_drive_prefix(path: str) -> bool:
    return (
        len(path) >= 2
        and path[1] == ":"
        and (("A" <= path[0] <= "Z") or ("a" <= path[0] <= "z"))
    )


def validate_canonical_source_path(relative_path: str) -> bytes:
    """Validate a source-relative POSIX path before any source file read."""
    if type(relative_path) is not str:
        raise PilotFailure("source path is not a canonical relative POSIX path")
    # Reject by character count before any bytes allocation, then count the
    # UTF-8 width incrementally so an oversized path never creates a second
    # path-sized buffer just to discover that it exceeds the bound.
    if len(relative_path) > _MAX_SOURCE_PATH_BYTES:
        raise PilotFailure("source path exceeds the configured byte limit")
    byte_length = 0
    for character in relative_path:
        codepoint = ord(character)
        if 0xD800 <= codepoint <= 0xDFFF:
            raise PilotFailure("source path is not valid UTF-8")
        if codepoint <= 0x7F:
            byte_length += 1
        elif codepoint <= 0x7FF:
            byte_length += 2
        elif codepoint <= 0xFFFF:
            byte_length += 3
        else:
            byte_length += 4
        if byte_length > _MAX_SOURCE_PATH_BYTES:
            raise PilotFailure("source path exceeds the configured byte limit")
    try:
        relative_path_bytes = relative_path.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise PilotFailure("source path is not valid UTF-8") from None
    path_parts = relative_path.split("/")
    if (
        relative_path != relative_path.strip()
        or relative_path.startswith("/")
        or chr(92) in relative_path
        or _has_windows_drive_prefix(relative_path)
        or any(part in {"", ".", ".."} for part in path_parts)
        or any(
            0x00 <= ord(char) <= 0x1F or 0x7F <= ord(char) <= 0x9F
            for char in relative_path
        )
    ):
        raise PilotFailure("source path is not a canonical relative POSIX path")
    return relative_path_bytes


def list_markdown_files(vault_root: Path) -> list[Path]:
    """Enumerate Markdown files without following symlinks or special files."""
    if ".." in vault_root.parts:
        raise PilotFailure("source root path contains a parent traversal component")
    try:
        root_candidate = vault_root.absolute()
    except (OSError, RuntimeError, ValueError):
        raise PilotFailure("source root cannot be resolved safely") from None
    for component in (root_candidate, *root_candidate.parents):
        try:
            if component.is_symlink():
                raise PilotFailure("source root path contains a symbolic link")
        except OSError:
            raise PilotFailure("source root path cannot be safely inspected") from None
    try:
        root = root_candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        raise PilotFailure("source root cannot be resolved safely") from None
    if not root.is_dir():
        raise PilotFailure("source root is not a directory")

    pending = [root]
    markdown_files: list[Path] = []
    entry_count = 0
    total_markdown_bytes = 0
    while pending:
        directory = pending.pop()
        try:
            entries = []
            with os.scandir(directory) as scan:
                for entry in scan:
                    entry_count += 1
                    if entry_count > _MAX_SOURCE_TREE_ENTRIES:
                        raise PilotFailure("source tree exceeds the configured entry limit")
                    entries.append(entry)
            entries.sort(key=lambda entry: (entry.name.casefold(), entry.name))
            for entry in entries:
                path = Path(entry.path)
                relative = path.relative_to(root).as_posix()
                try:
                    if entry.is_symlink():
                        raise PilotFailure(
                            "source tree contains a symbolic link: " + relative
                        )
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif entry.is_file(follow_symlinks=False):
                        if path.suffix.lower() == ".md":
                            validate_canonical_source_path(relative)
                            info = entry.stat(follow_symlinks=False)
                            if info.st_size > _MAX_MARKDOWN_DOCUMENT_BYTES:
                                raise PilotFailure(
                                    "Markdown document exceeds the configured byte limit: "
                                    + relative
                                )
                            markdown_files.append(path)
                            if len(markdown_files) > _MAX_MARKDOWN_DOCUMENTS:
                                raise PilotFailure(
                                    "source tree exceeds the Markdown document limit"
                                )
                            total_markdown_bytes += info.st_size
                            if total_markdown_bytes > _MAX_TOTAL_MARKDOWN_BYTES:
                                raise PilotFailure(
                                    "source tree exceeds the configured Markdown byte limit"
                                )
                    else:
                        raise PilotFailure(
                            "source tree contains a non-regular filesystem entry: "
                            + relative
                        )
                except OSError:
                    raise PilotFailure(
                        "source tree changed during safe enumeration: " + relative
                    ) from None
        except OSError:
            raise PilotFailure("source tree cannot be safely enumerated") from None

    return sorted(
        markdown_files,
        key=lambda item: (
            item.relative_to(root).as_posix().casefold(),
            item.relative_to(root).as_posix(),
        ),
    )


def load_node_identity_inventory(database_path):
    """Return a streaming digest of the persisted source-path/Node-ID/Content-Hash tuples."""
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("PRAGMA query_only = ON")
        # E1 creates this partial unique index for source-address-v1. Require
        # it explicitly, so uniqueness is enforced by SQLite rather than by
        # allocating a Python set containing every Node ID.
        index_metadata = next(
            (
                row
                for row in connection.execute("PRAGMA index_list(structural_nodes)")
                if row[1] == "idx_nodes_node_id"
            ),
            None,
        )
        index_columns = (
            tuple(row[2] for row in connection.execute('PRAGMA index_info("idx_nodes_node_id")'))
            if index_metadata is not None
            else []
        )
        index_sql_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
            ("idx_nodes_node_id",),
        ).fetchone()
        index_sql = (
            " ".join(index_sql_row[0].casefold().split())
            if index_sql_row is not None and isinstance(index_sql_row[0], str)
            else None
        )
        has_canonical_unique_node_id_index = (
            index_metadata is not None
            and index_metadata[2] == 1
            and index_metadata[4] == 1
            and len(index_columns) == 1
            and index_columns == ("node_id",)
            and index_sql
            == (
                "create unique index idx_nodes_node_id "
                "on structural_nodes(node_id) where node_id is not null"
            )
        )
        if not has_canonical_unique_node_id_index:
            raise PilotFailure(
                "full-corpus E1 identity inventory lacks its canonical unique Node ID index"
            )

        total_rows, non_null_node_ids = connection.execute(
            "SELECT COUNT(*), COUNT(node_id) FROM structural_nodes"
        ).fetchone()
        if total_rows != non_null_node_ids:
            raise PilotFailure(
                "full-corpus E1 identity inventory contains missing Node IDs"
            )

        digest = hashlib.sha256()
        digest.update(b"sfra-source-path-node-id-content-hash-inventory-v1\0")
        digest.update(int(total_rows).to_bytes(8, "big"))
        observed_rows = 0
        cursor = connection.execute(
            """
            SELECT documents.source_path, structural_nodes.node_id,
                   structural_nodes.content_hash
            FROM structural_nodes INDEXED BY idx_nodes_node_id
            JOIN documents USING (document_pk)
            WHERE structural_nodes.node_id IS NOT NULL
            ORDER BY structural_nodes.node_id
            """
        )
        for row in cursor:
            source_path, node_id, content_hash = row
            try:
                validate_canonical_source_path(source_path)
            except PilotFailure:
                raise PilotFailure(
                    "full-corpus E1 identity inventory contains malformed values"
                ) from None
            if (
                not isinstance(node_id, str)
                or re.fullmatch(r"node_[0-9a-f]{64}", node_id) is None
                or not isinstance(content_hash, str)
                or re.fullmatch(r"sha256:[0-9a-f]{64}", content_hash) is None
            ):
                raise PilotFailure(
                    "full-corpus E1 identity inventory contains malformed values"
                )
            for value in row:
                encoded = value.encode("utf-8")
                digest.update(len(encoded).to_bytes(8, "big"))
                digest.update(encoded)
            observed_rows += 1
        if observed_rows != total_rows:
            raise PilotFailure(
                "full-corpus E1 identity inventory contains unlinked or missing rows"
            )
        return {
            "node_count": observed_rows,
            "unique_node_ids": observed_rows,
            "sha256": "sha256:" + digest.hexdigest(),
        }
    finally:
        connection.close()


def verify_source_node_identity_inventory(database_path, vault_root, markdown_files=None):
    """Match every source node to its exact persisted E1 identity without a corpus-sized set."""
    from sfra_indexer import parse_markdown, read_vault_markdown_file, source_address_node_ids

    namespace = "github:yeatu/obsidianGP@main:ГП"
    if markdown_files is None:
        markdown_files = list_markdown_files(vault_root)

    connection = sqlite3.connect(database_path)
    try:
        connection.execute("PRAGMA query_only = ON")
        verified_nodes = 0
        for source_file in markdown_files:
            try:
                relative_path = source_file.relative_to(vault_root).as_posix()
            except (OSError, RuntimeError, ValueError):
                raise PilotFailure("source Markdown path is outside the pinned root") from None
            validate_canonical_source_path(relative_path)
            markdown_text = read_vault_markdown_file(vault_root, relative_path)
            if not isinstance(markdown_text, str):
                raise PilotFailure("Markdown reader returned a non-text document")
            markdown_text = str.__str__(markdown_text)
            line_separators = (
                markdown_text.count("\n")
                + markdown_text.count("\r")
                - markdown_text.count("\r\n")
            )
            line_count = line_separators + (
                1 if markdown_text and not markdown_text.endswith(("\n", "\r")) else 0
            )
            if line_count > _MAX_MARKDOWN_LINES_PER_DOCUMENT:
                raise PilotFailure(
                    "Markdown document exceeds the configured line-count limit: "
                    + relative_path
                )

            try:
                parsed = parse_markdown(markdown_text, relative_path)
                nodes = []
                for node in parsed.iter_nodes():
                    if len(nodes) >= _MAX_NODES_PER_DOCUMENT:
                        raise PilotFailure(
                            "Markdown document exceeds the configured structural-node limit: "
                            + relative_path
                        )
                    nodes.append(node)
                final_by_key = source_address_node_ids(namespace, parsed)
            except PilotFailure:
                raise
            except Exception:
                raise PilotFailure(
                    "Markdown document source identities could not be reconstructed safely: "
                    + relative_path
                ) from None

            if len(final_by_key) != len(nodes):
                raise PilotFailure(
                    "source identity reconstruction did not cover every document node: "
                    + relative_path
                )

            # The persisted unique index makes each lookup bounded. Comparing
            # path and content hash prevents a same-shaped but unrelated ID
            # from being mistaken for coverage of this exact source fragment.
            for node in nodes:
                node_id = final_by_key.get(node.local_key)
                if (
                    not isinstance(node_id, str)
                    or re.fullmatch(r"node_[0-9a-f]{64}", node_id) is None
                ):
                    raise PilotFailure(
                        "source identity reconstruction produced a malformed Node ID: "
                        + relative_path
                    )
                persisted = connection.execute(
                    """
                    SELECT documents.source_path, structural_nodes.content_hash
                    FROM structural_nodes INDEXED BY idx_nodes_node_id
                    JOIN documents USING (document_pk)
                    WHERE structural_nodes.node_id = ?
                    """,
                    (node_id,),
                ).fetchone()
                if (
                    persisted is None
                    or persisted[0] != relative_path
                    or persisted[1] != sha256_text(node.raw_text)
                ):
                    raise PilotFailure(
                        "persisted E1 identity does not match the exact source node inventory"
                    )
                verified_nodes += 1

        database_node_count = connection.execute(
            "SELECT COUNT(*) FROM structural_nodes"
        ).fetchone()[0]
        if verified_nodes != database_node_count:
            raise PilotFailure(
                "source-derived identities do not cover the complete persisted E1 node inventory"
            )
        return verified_nodes
    finally:
        connection.close()


def make_runtime(snapshot):
    from sfra_indexer import read_source_scope, resolve_current_node
    from sfra_search.runtime import search_structural_database
    from sfra_context_builder import ContextBuilder, TiktokenCounter
    from sfra_context_integrations import (
        E1DependencyResolver, E1SourceReader, E2SearchAdapter, SearchVaultService
    )
    from sfra_context_integrations.pipeline import (
        ContextIntegrationPipeline, SourceReadRequest
    )

    counter = TiktokenCounter("o200k_base")
    api = SimpleNamespace(
        read_source_scope=read_source_scope,
        resolve_current_node=resolve_current_node,
    )
    reader = E1SourceReader(api, snapshot, counter)
    # Use the deployed adapter's default result window; a smaller pilot-only
    # cap can hide relevant source nodes from the semantic acceptance cases.
    adapter = E2SearchAdapter(
        snapshot, reader, search_call=search_structural_database
    )
    pipeline = ContextIntegrationPipeline(
        pinned_snapshot=snapshot,
        search_adapter=adapter,
        context_builder=ContextBuilder(counter),
        source_reader=reader,
        dependency_resolver=E1DependencyResolver(reader),
    )
    return reader, adapter, SearchVaultService(pipeline), SourceReadRequest


def find_candidate(
    search_result,
    expected_path,
    expected_heading=None,
    expected_content_terms=None,
):
    candidates = search_result.batch.candidates
    required_terms = tuple(expected_content_terms or ())

    def matches_expected_content(item):
        raw_text = getattr(item, "raw_text", "")
        if type(raw_text) is not str:
            return False
        folded = _visible_markdown_body_text_for_semantic_checks(raw_text).casefold()
        return all(term.casefold() in folded for term in required_terms)

    def set_candidate_failure_phase(phase_code: str) -> None:
        # Keep unit tests and non-pilot callers independent of W1 diagnostics.
        if _PILOT_DIAGNOSTIC_STAGE == "w1_case" and _PILOT_DIAGNOSTIC_CASE_INDEX is not None:
            set_pilot_diagnostic_phase(phase_code)

    path_matches = [
        item for item in candidates
        if getattr(item, "source_path", None) == expected_path
    ]
    heading_matches = path_matches
    if expected_heading is not None:
        heading_matches = [
            item for item in path_matches
            if expected_heading in tuple(getattr(item, "heading_path", ()) or ())
        ]
    body_matches = [
        item for item in heading_matches
        if matches_expected_content(item)
    ]
    if path_matches and heading_matches and not body_matches and required_terms:
        term_match_counts = [
            sum(
                1 for item in heading_matches
                if (
                    type(getattr(item, "raw_text", None)) is str
                    and term.casefold()
                    in _visible_markdown_body_text_for_semantic_checks(item.raw_text).casefold()
                )
            )
            for term in required_terms
        ]
        set_pilot_candidate_counts({
            "candidate_count": len(candidates),
            "path_match_count": len(path_matches),
            "heading_match_count": len(heading_matches),
            "body_match_count": len(body_matches),
            "raw_text_present_count": sum(
                1 for item in candidates if type(getattr(item, "raw_text", None)) is str
            ),
            "term_match_counts": term_match_counts,
        })
    if not path_matches:
        set_candidate_failure_phase("candidate_path_missing")
    elif expected_heading is not None and not heading_matches:
        set_candidate_failure_phase("candidate_heading_missing")
    elif not body_matches:
        set_candidate_failure_phase("candidate_body_missing")
    match = body_matches[0] if body_matches else None
    if match is None:
        observed = [
            {
                "source_path": getattr(item, "source_path", None),
                "heading_path": list(getattr(item, "heading_path", ()) or ()),
                "content_terms_found": [
                    term for term in required_terms
                    if (
                        type(getattr(item, "raw_text", None)) is str
                        and term.casefold()
                        in _visible_markdown_body_text_for_semantic_checks(item.raw_text).casefold()
                    )
                ],
            }
            for item in candidates[:10]
        ]
        requirement = "path"
        if expected_heading is not None:
            requirement += " and heading"
        if required_terms:
            requirement += " and expected content"
        raise PilotFailure(
            "expected " + requirement + " not retrieved: "
            + expected_path
            + ("; heading: " + expected_heading if expected_heading is not None else "")
            + ("; content terms: " + str(list(required_terms)) if required_terms else "")
            + "; candidates: " + str(observed)
        )
    return match, len(candidates)


def run_case(spec, snapshot, runtime, second_runtime):
    from sfra_context_builder import parse_search_request

    reader, _, service, _ = runtime
    reader2, _, _, _ = second_runtime
    request = parse_search_request({
        "query": spec["query"],
        "task": "SFRA real-materials pilot " + spec["label"],
        "budget_tokens": 6000,
    })

    # One pipeline call supplies both E2 candidates and the B1 Context Pack.
    # Exact E1 source reads below use the same pinned E3 reader directly, and
    # the second fresh index verifies the same logical ID without a duplicate
    # repeat search over the full corpus.
    integrated = service.search(request)
    candidate, count = find_candidate(integrated.search, spec["expected_path"])

    address = reader.resolve_current_node(candidate.node_id, snapshot.ref)
    if address.get("status") != "ok":
        raise PilotFailure(spec["label"] + ": current-node resolution failed")
    if address.get("address", {}).get("content_hash") != candidate.content_hash:
        raise PilotFailure(spec["label"] + ": E1/E2 Content Hash mismatch")

    node_read = reader.read_scope(candidate.node_id, candidate.content_hash, "node", snapshot.ref)
    document_read = reader.read_scope(
        candidate.node_id, candidate.content_hash, "document", snapshot.ref
    )
    if node_read.get("status") != "ok" or not node_read.get("fragments"):
        raise PilotFailure(spec["label"] + ": node source read failed")
    if document_read.get("status") != "ok" or not document_read.get("fragments"):
        raise PilotFailure(spec["label"] + ": document source read failed")

    node = node_read["fragments"][0]
    document = next(
        (item for item in document_read["fragments"] if item.get("role") == "document"),
        document_read["fragments"][0],
    )
    if sha256_text(node["raw_text"]) != candidate.content_hash:
        raise PilotFailure(spec["label"] + ": node hash verification failed")
    if sha256_text(document["raw_text"]) != candidate.document_hash:
        raise PilotFailure(spec["label"] + ": document hash verification failed")

    second_address = reader2.resolve_current_node(candidate.node_id, second_runtime[0].pinned_snapshot.ref)
    stable = (
        second_address.get("status") == "ok"
        and second_address.get("address", {}).get("content_hash") == candidate.content_hash
        and second_address.get("address", {}).get("source_path") == candidate.source_path
    )
    if not stable:
        raise PilotFailure(spec["label"] + ": Node ID changed across independent full-corpus builds")

    pack = integrated.context_pack
    if pack.get("status") not in {"ok", "budget_limited"}:
        raise PilotFailure(spec["label"] + ": unexpected B1 Context Pack status")

    return {
        "case": spec["label"],
        "query": spec["query"],
        "matched_path": candidate.source_path,
        "candidate_count": count,
        "node_id": candidate.node_id,
        "content_hash": candidate.content_hash,
        "document_hash": candidate.document_hash,
        "relevance_tier": candidate.relevance_tier,
        "node_read_status": node_read["status"],
        "node_bytes": len(node["raw_text"].encode("utf-8")),
        "document_read_status": document_read["status"],
        "document_bytes": len(document["raw_text"].encode("utf-8")),
        "node_hash_verified": True,
        "document_hash_verified": True,
        "context_pack_status": pack["status"],
        "included": len(pack.get("Included", [])),
        "deferred": len(pack.get("Deferred", [])),
        "stable_node_id_on_fresh_build": stable,
    }


class InMemoryIssueClient:
    """GitHub REST-shaped in-memory adapter; no network methods or token."""

    def __init__(self):
        self.issues = {}
        self.comments = {}

    def set_issue(self, number, body):
        self.issues[number] = {
            "number": number,
            "title": "[SFRA] read-only real-materials pilot",
            "body": body,
            "user": {"login": "yeatu"},
        }

    def get_issue(self, number):
        return dict(self.issues[number])

    def list_comments(self, number):
        return list(self.comments.get(number, []))

    def create_comment(self, number, body):
        self.comments.setdefault(number, []).append({
            "body": body,
            "user": {
                "login": "github-actions[bot]",
                "id": 41898282,
                "type": "Bot",
            },
        })


class CapturingApplication:
    def __init__(self, service, method, expected_snapshot=None):
        self.service = service
        self.method = method
        self.expected_snapshot = expected_snapshot
        self.last_result = None
        self.last_error_type = None
        self.last_request = None
        self.last_request_type = None
        self.last_result_snapshot_type = None
        self.last_result_snapshot_matches = None

    def _capture(self, request, call):
        self.last_result = None
        self.last_error_type = None
        self.last_request = request
        self.last_request_type = type(request).__name__
        self.last_result_snapshot_type = None
        self.last_result_snapshot_matches = None
        try:
            result = call(request)
        except Exception as exc:
            self.last_error_type = type(exc).__name__
            raise
        self.last_result = result
        result_snapshot = getattr(result, "snapshot", None)
        if result_snapshot is None:
            result_snapshot = getattr(
                getattr(result, "request", None), "snapshot", None
            )
        if result_snapshot is not None:
            self.last_result_snapshot_type = type(result_snapshot).__name__
            if self.expected_snapshot is not None:
                self.last_result_snapshot_matches = result_snapshot == self.expected_snapshot
        return result

    def search(self, request):
        if self.method != "search":
            raise PilotFailure("capturing application is not a search service")
        return self._capture(request, self.service.search)

    def read(self, request):
        if self.method != "read":
            raise PilotFailure("capturing application is not a read service")
        return self._capture(request, self.service.read)


def extract_json_section(comment, heading):
    heading_pos = comment.find(heading)
    if heading_pos < 0:
        safe_headings = [
            line[:120] for line in comment.splitlines()[:8]
            if line.startswith("SFRA ") or line.startswith("<!-- SFRA")
        ]
        raise PilotFailure(
            "W1 in-memory comment is missing " + heading
            + "; safe headings=" + repr(safe_headings)
        )

    opening_pattern = r"[ \t]{0,3}" + chr(96) * 3 + r"json[ \t]*"
    closing_pattern = r"[ \t]{0,3}" + chr(96) * 3 + r"+[ \t]*"

    def next_line(start):
        line_end = comment.find("\n", start)
        if line_end < 0:
            line = comment[start:]
            next_start = None
        else:
            line = comment[start:line_end]
            next_start = line_end + 1
        if line.endswith("\r"):
            line = line[:-1]
        return line, next_start

    # Markdown fences delimit whole lines. A raw_text JSON string may itself
    # contain triple backticks, so a substring search can truncate valid JSON.
    line_start = comment.find("\n", heading_pos + len(heading))
    if line_start < 0:
        raise PilotFailure("W1 in-memory section has no JSON fence: " + heading)
    cursor = line_start + 1
    payload_start = None
    while cursor is not None:
        line, next_start = next_line(cursor)
        if re.fullmatch(opening_pattern, line):
            if next_start is None:
                raise PilotFailure("W1 in-memory JSON section has no payload line: " + heading)
            payload_start = next_start
            break
        cursor = next_start

    if payload_start is None:
        raise PilotFailure("W1 in-memory section has no JSON fence: " + heading)

    payload_end = None
    cursor = payload_start
    while cursor is not None:
        line, next_start = next_line(cursor)
        if re.fullmatch(closing_pattern, line):
            payload_end = cursor
            break
        cursor = next_start

    if payload_end is None:
        raise PilotFailure("W1 in-memory section has no closing fence: " + heading)

    encoded = comment[payload_start:payload_end].strip("\r\n")
    return json.loads(encoded)


def _projection_item_value(item, key):
    if isinstance(item, dict):
        return item.get(key)
    return getattr(item, key, None)


def _items_for_node(items, node_id):
    return [
        item for item in items
        if _projection_item_value(item, "node_id") == node_id
    ]


def _source_paths_from_items(items):
    return tuple(
        path for path in (
            _projection_item_value(item, "source_path") for item in items
        )
        if isinstance(path, str)
    )


def _verified_content_identities(items):
    """Return exact path/Node-ID/digest triples only when projected bytes verify."""
    identities = []
    for item in items:
        source_path = _projection_item_value(item, "source_path")
        node_id = _projection_item_value(item, "node_id")
        content_hash = _projection_item_value(item, "content_hash")
        raw_text = _projection_item_value(item, "raw_text")
        if (
            type(source_path) is not str
            or not source_path
            or type(node_id) is not str
            or re.fullmatch(r"node_[0-9a-f]{64}", node_id) is None
            or type(content_hash) is not str
            or re.fullmatch(r"sha256:[0-9a-f]{64}", content_hash) is None
            or type(raw_text) is not str
            or sha256_text(raw_text) != content_hash
        ):
            continue
        identities.append((source_path, node_id, content_hash))
    return tuple(identities)


def require_prior_unfiltered_hit(case_label, query, excluded_paths, prior_case, observations):
    """Prove one identical, digest-verified node was visible on all three surfaces."""
    prior = observations.get(prior_case)
    if prior is None:
        raise PilotFailure(case_label + ": prior unfiltered case was not executed")
    if prior.get("query") != query:
        raise PilotFailure(case_label + ": prior unfiltered query does not match the filtered query")
    common = set(prior.get("candidate_content_identities", ()))
    common.intersection_update(prior.get("b1_content_identities", ()))
    common.intersection_update(prior.get("w1_content_identities", ()))
    matched = sorted(
        identity[0] for identity in common if identity[0] in excluded_paths
    )
    if not matched or prior.get("w1_content_status") != "included":
        raise PilotFailure(
            case_label + ": excluded path was not previously visible with identical verified content in Search, B1 and W1"
        )
    return matched[0]


def require_prior_unfiltered_non_task_hit(
    case_label,
    query,
    excluded_paths,
    prior_case,
    observations,
    filtered_candidate_items,
    filtered_b1_retrieval_items,
    filtered_w1_retrieval_items,
):
    """Prove the exact prior non-task node disappears when task markers are required."""
    prior = observations.get(prior_case)
    if prior is None:
        raise PilotFailure(case_label + ": prior unfiltered case was not executed")
    if prior.get("query") != query:
        raise PilotFailure(case_label + ": prior unfiltered query does not match the filtered query")
    identity = prior.get("selected_content_identity")
    if (
        type(identity) is not tuple
        or len(identity) != 3
        or type(identity[0]) is not str
        or type(identity[1]) is not str
        or re.fullmatch(r"node_[0-9a-f]{64}", identity[1]) is None
        or type(identity[2]) is not str
        or re.fullmatch(r"sha256:[0-9a-f]{64}", identity[2]) is None
    ):
        raise PilotFailure(case_label + ": prior unfiltered result has no exact selected node identity")
    try:
        validate_canonical_source_path(identity[0])
    except PilotFailure:
        raise PilotFailure(case_label + ": prior unfiltered selected node path is not canonical") from None
    if identity[0] in excluded_paths:
        raise PilotFailure(case_label + ": prior non-task node is also excluded by source path")
    if prior.get("w1_content_status") != "included":
        raise PilotFailure(case_label + ": prior non-task node was not included in W1")
    if prior.get("selected_content_visible_as_retrieval_candidate_on_all_surfaces") is not True:
        raise PilotFailure(
            case_label + ": prior non-task node was not a retrieval candidate on SearchVault, B1 and W1"
        )
    if prior.get("selected_content_has_task_marker") is not False:
        raise PilotFailure(case_label + ": prior selected node was not proven free of task markers")
    filtered_surfaces = (
        ("SearchVault", filtered_candidate_items),
        ("B1 retrieval", filtered_b1_retrieval_items),
        ("W1 retrieval", filtered_w1_retrieval_items),
    )
    for surface_label, items in filtered_surfaces:
        current_identities = _verified_content_identities(items)
        if len(current_identities) != len(items):
            raise PilotFailure(
                case_label + ": filtered " + surface_label
                + " candidate identity could not be verified"
            )
        if any(item[1] == identity[1] for item in current_identities):
            raise PilotFailure(
                case_label + ": literal task-marker filter retained the prior non-task Node ID in "
                + surface_label
            )
    return identity[0]


def _retrieval_candidate_projection_items(items):
    """Validate inclusion reasons, then exclude required context from retrieval-only filters."""
    retrieval_items = []
    allowed_reasons = {
        "retrieval_candidate",
        "required_dependency",
        "required_parent_context",
    }
    for item in items:
        inclusion_reason = _projection_item_value(item, "inclusion_reason")
        if type(inclusion_reason) is not str or inclusion_reason not in allowed_reasons:
            raise PilotFailure(
                "W1 projection item has an unsupported inclusion reason"
            )
        if inclusion_reason == "retrieval_candidate":
            retrieval_items.append(item)
    return retrieval_items


def _search_diagnostic_details(search_result, code):
    for item in getattr(search_result, "diagnostics", ()):
        if isinstance(item, dict) and item.get("code") == code:
            details = item.get("details", {})
            return details if isinstance(details, dict) else {}
    return None


def require_target_in_search_pack(
    case_label,
    target_node_id,
    target_path,
    context_pack_items,
    projected_items,
    projection_content_status,
    target_content_hash,
):
    """Require the exact selected node identity and content digest in B1 and W1."""
    if (
        not isinstance(target_content_hash, str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", target_content_hash) is None
    ):
        raise PilotFailure(case_label + ": SearchVault candidate has no valid content hash")
    b1_matches = _items_for_node(context_pack_items, target_node_id)
    w1_matches = _items_for_node(projected_items, target_node_id)
    if len(b1_matches) != 1:
        raise PilotFailure(
            case_label + ": selected Node ID is not included exactly once in the B1 Context Pack"
        )
    if len(w1_matches) != 1:
        raise PilotFailure(
            case_label + ": selected Node ID is not included exactly once in the W1 search projection"
        )
    for label, item in (("B1 Context Pack", b1_matches[0]), ("W1 search projection", w1_matches[0])):
        if _projection_item_value(item, "source_path") != target_path:
            raise PilotFailure(
                case_label + ": selected Node ID has a mismatched source path in " + label
            )
        if _projection_item_value(item, "content_hash") != target_content_hash:
            raise PilotFailure(
                case_label + ": selected Node ID has a mismatched content hash in " + label
            )
    if projection_content_status != "included":
        raise PilotFailure(
            case_label + ": W1 search projection does not expose included content"
        )
    return b1_matches[0], w1_matches[0]


def _same_line_code_span_end(line, position, delimiter_length):
    """Return a same-line matching code-span end, or None for a literal run."""
    backtick = chr(96)
    cursor = position
    while cursor < len(line):
        if line[cursor] != backtick:
            cursor += 1
            continue
        run_end = cursor + 1
        while run_end < len(line) and line[run_end] == backtick:
            run_end += 1
        # Backslash escapes do not apply inside a code span, so even a
        # backslash immediately before this run cannot escape its closing role.
        if run_end - cursor == delimiter_length:
            return run_end
        cursor = run_end
    return None


def _markdown_container_content(line):
    """Return fence-detection text after blockquote/list container prefixes."""
    position = 0
    quote_depth = 0
    list_indent = 0
    while True:
        remaining = line[position:]
        quote = re.match(r"^ {0,3}> ?", remaining)
        if quote is not None:
            position += quote.end()
            quote_depth += 1
            continue
        list_marker = re.match(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])[ \t]", remaining)
        if list_marker is not None:
            position += list_marker.end()
            list_indent += list_marker.end()
            continue
        break
    quote_line = line
    quote_position = 0
    while True:
        quote = re.match(r"^ {0,3}> ?", quote_line[quote_position:])
        if quote is None:
            break
        quote_position += quote.end()
    quote_line = quote_line[quote_position:]
    return line[position:], quote_line, quote_depth, list_indent

def _markdown_fence_closing_candidates(line, quote_depth, list_indent):
    """Strip the opening fence's list/blockquote containers in either nesting order."""
    pending = [(line, quote_depth, list_indent == 0)]
    visited = set()
    candidates = []
    while pending:
        remaining, quotes_left, list_consumed = pending.pop()
        state = (remaining, quotes_left, list_consumed)
        if state in visited:
            continue
        visited.add(state)
        if quotes_left == 0 and list_consumed:
            candidates.append(remaining)
            continue
        if quotes_left:
            quote = re.match(r"^ {0,3}> ?", remaining)
            if quote is not None:
                pending.append(
                    (remaining[quote.end():], quotes_left - 1, list_consumed)
                )
        if not list_consumed:
            list_prefix = " " * list_indent
            if remaining.startswith(list_prefix):
                pending.append(
                    (remaining[list_indent:], quotes_left, True)
                )
    return candidates


def _markdown_lines_outside_fenced_blocks(raw_text):
    """Return Markdown lines outside fenced blocks and inline HTML comments."""
    protected_text, code_span_less_than = _protect_inline_code_spans_from_block_markup(raw_text)
    visible_lines = []
    fence_char = None
    fence_length = 0
    fence_quote_depth = None
    fence_list_indent = None
    in_html_comment = False
    in_indented_code = False
    in_raw_html_block = False
    raw_html_block_tags = (
        "address|article|aside|base|basefont|blockquote|body|caption|center|col|"
        "colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|"
        "footer|form|frame|frameset|h1|h2|h3|h4|h5|h6|head|header|hr|html|"
        "iframe|legend|li|link|main|menu|menuitem|meta|nav|noframes|ol|"
        "optgroup|option|p|param|search|section|source|summary|table|tbody|"
        "td|tfoot|th|thead|title|tr|track|ul"
    )
    raw_html_block_start = re.compile(
        r"^ {0,3}</?(?:" + raw_html_block_tags + r")(?=[\s/>])",
        re.IGNORECASE,
    )
    backtick = chr(96)
    lines = re.split(r"\r\n|\r|\n", protected_text)
    # A final line terminator closes the last source line; it does not create
    # an additional Markdown line for structural inventory purposes.
    if protected_text.endswith(("\n", "\r")):
        lines.pop()
    for line in lines:
        container_line, blockquote_line, blockquote_depth, list_indent = _markdown_container_content(line)
        if fence_char is not None:
            if blockquote_depth == fence_quote_depth:
                for closing_line in _markdown_fence_closing_candidates(
                    line,
                    fence_quote_depth,
                    fence_list_indent or 0,
                ):
                    closing = re.match(r"^ {0,3}(\x60+|~+)[ \t]*$", closing_line)
                    if (
                        closing is not None
                        and closing.group(1)[0] == fence_char
                        and len(closing.group(1)) >= fence_length
                    ):
                        fence_char = None
                        fence_length = 0
                        fence_quote_depth = None
                        fence_list_indent = None
                        break
            continue

        if not in_raw_html_block:
            opening = re.match(r"^ {0,3}(\x60{3,}|~{3,})(.*)$", container_line)
            if not in_html_comment and opening is not None:
                marker = opening.group(1)
                info = opening.group(2)
                if marker[0] != backtick or backtick not in info:
                    fence_char = marker[0]
                    fence_length = len(marker)
                    fence_quote_depth = blockquote_depth
                    fence_list_indent = list_indent
                    in_indented_code = False
                    continue

            if not in_html_comment and raw_html_block_start.match(container_line):
                in_raw_html_block = True
                in_indented_code = False

        # A CommonMark raw HTML block is opaque to Markdown block parsing
        # until its terminating blank line. Its indented text is still HTML
        # content, not an indented Markdown code block.
        inside_raw_html_block = in_raw_html_block
        if inside_raw_html_block and not container_line.strip():
            in_raw_html_block = False
            inside_raw_html_block = True

        # CommonMark indented code blocks are non-rendered source code too.
        # Preserve their blank-line boundaries but never feed their contents
        # to semantic, heading, task-marker, or HTML-comment extraction.
        if not in_html_comment and not inside_raw_html_block:
            if in_indented_code:
                if not container_line.strip():
                    visible_lines.append("")
                    continue
                if container_line.startswith("    ") or container_line.startswith("\t"):
                    visible_lines.append("")
                    continue
                in_indented_code = False
            if container_line.startswith("    ") or container_line.startswith("\t"):
                in_indented_code = True
                visible_lines.append("")
                continue

        # A leading HTML comment is not whitespace. Keep a barrier so text
        # after it cannot be promoted into an ATX heading or task-list line.
        visible_parts = []
        position = 0
        commented_prefix = False
        visible_prefix_has_non_whitespace = False
        while position < len(line):
            if in_html_comment:
                if not visible_prefix_has_non_whitespace:
                    commented_prefix = True
                closing_index = line.find("-->", position)
                if closing_index < 0:
                    position = len(line)
                    break
                in_html_comment = False
                position = closing_index + 3
                continue

            if line[position] == backtick:
                run_end = position + 1
                while run_end < len(line) and line[run_end] == backtick:
                    run_end += 1
                backslashes = 0
                check = position - 1
                while check >= 0 and line[check] == chr(92):
                    backslashes += 1
                    check -= 1
                if backslashes % 2 == 0:
                    close_end = _same_line_code_span_end(
                        line,
                        run_end,
                        run_end - position,
                    )
                    if close_end is not None:
                        visible_span = line[position:close_end]
                        visible_parts.append(visible_span)
                        if visible_span.strip():
                            visible_prefix_has_non_whitespace = True
                        position = close_end
                        continue
                visible_run = line[position:run_end]
                visible_parts.append(visible_run)
                if visible_run.strip():
                    visible_prefix_has_non_whitespace = True
                position = run_end
                continue

            if line.startswith("<!--", position):
                if not visible_prefix_has_non_whitespace:
                    commented_prefix = True
                closing_index = line.find("-->", position + 4)
                if closing_index < 0:
                    in_html_comment = True
                    position = len(line)
                    break
                position = closing_index + 3
                continue

            character = line[position]
            visible_parts.append(character)
            if not character.isspace():
                visible_prefix_has_non_whitespace = True
            position += 1

        visible_line = "".join(visible_parts)
        if commented_prefix:
            visible_line = "\x00" + visible_line
        visible_lines.append(visible_line)
    return [line.replace(code_span_less_than, "<") for line in visible_lines]



class _VisibleSemanticHTMLParser(HTMLParser):
    """Collect Markdown prose while excluding non-visible raw HTML sections."""

    _BLOCK_TAGS = frozenset({
        "address", "article", "aside", "blockquote", "br", "dd", "details",
        "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form",
        "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main",
        "nav", "ol", "p", "section", "summary", "table", "tbody", "td",
        "tfoot", "th", "thead", "tr", "ul",
    })
    _HIDDEN_TAGS = frozenset({
        "head",
        "iframe",
        "noframes",
        "noscript",
        "pre",
        "script",
        "style",
        "template",
        "textarea",
        "title",
    })

    def __init__(
        self,
        *,
        hide_code: bool = False,
        hide_headings: bool = False,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self._hide_code = hide_code
        self._hide_headings = hide_headings
        self._hidden_tags: list[str] = []
        self._details_stack: list[dict[str, bool | int | None]] = []
        self._element_stack: list[str] = []
        self._block_tags: list[str] = []
        self._structural_line_blocked = False
        self._structural_line_has_visible_text = False
        self._visible_parts: list[str] = []


    def _is_content_hidden(self) -> bool:
        if self._hidden_tags:
            return True
        return any(
            state["inherited_hidden"]
            or (not state["open"] and not state["summary_open"])
            for state in self._details_stack
        )

    def _block_structural_line_if_empty(self) -> None:
        """Keep a hidden/block HTML prefix from promoting its same-line suffix."""
        if not self._hide_code or self._structural_line_has_visible_text:
            return
        if not self._structural_line_blocked:
            self._visible_parts.append("\x00")
        self._structural_line_blocked = True

    def handle_starttag(self, tag: str, attrs) -> None:
        attribute_values = {
            name.casefold(): value
            for name, value in attrs
            if type(name) is str
        }
        style_values = [
            value
            for name, value in attrs
            if type(name) is str and name.casefold() == "style"
        ]
        hidden_presentation = any(
            (
                name.casefold() == "display"
                and type(value) is str
                and value.strip().casefold() == "none"
            )
            or (
                name.casefold() == "visibility"
                and type(value) is str
                and value.strip().casefold() in {"hidden", "collapse"}
            )
            or (
                name.casefold() == "opacity"
                and type(value) is str
                and re.fullmatch(
                    r"(?:0+(?:\.0*)?|\.0+)(?:%)?",
                    value.strip().casefold(),
                ) is not None
            )
            for name, value in attrs
            if type(name) is str
        )
        hidden_style = False
        for style_value in style_values:
            if type(style_value) is not str:
                continue
            for declaration in style_value.split(";"):
                property_name, separator, property_value = declaration.partition(":")
                if not separator:
                    continue
                property_name = property_name.strip().casefold()
                property_value = property_value.split("!", 1)[0].strip().casefold()
                if (
                    (property_name == "display" and property_value == "none")
                    or (
                        property_name == "visibility"
                        and property_value in {"hidden", "collapse"}
                    )
                    or (
                        property_name == "content-visibility"
                        and property_value == "hidden"
                    )
                    or (
                        property_name == "opacity"
                        and re.fullmatch(r"(?:0+(?:\.0*)?|\.0+)(?:%)?", property_value)
                        is not None
                    )
                ):
                    hidden_style = True
                    break
            if hidden_style:
                break

        if tag == "details":
            inherited_hidden = self._is_content_hidden()
            self._details_stack.append({
                "open": "open" in attribute_values,
                "summary_seen": False,
                "summary_open": False,
                "summary_element_depth": None,
                "element_depth": len(self._element_stack),
                "inherited_hidden": inherited_hidden,
            })
            if not self._hide_code and not inherited_hidden:
                self._visible_parts.append("\n")
        elif tag == "summary" and self._details_stack:
            state = self._details_stack[-1]
            is_direct_child = (
                bool(self._element_stack)
                and self._element_stack[-1] == "details"
                and len(self._element_stack) == state["element_depth"] + 1
            )
            if (
                is_direct_child
                and not state["open"]
                and not state["summary_seen"]
                and not state["inherited_hidden"]
            ):
                state["summary_seen"] = True
                state["summary_open"] = True
                state["summary_element_depth"] = len(self._element_stack)

        hidden_element = (
            "hidden" in attribute_values
            or hidden_style
            or hidden_presentation
            or (tag == "dialog" and "open" not in attribute_values)
        )
        void_element = tag in {
            "area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr",
        }
        if not void_element:
            self._element_stack.append(tag)
        if (
            tag in self._HIDDEN_TAGS
            or (self._hide_headings and tag in {"h1", "h2", "h3", "h4", "h5", "h6"})
            or (tag == "code" and self._hide_code)
            or (hidden_element and not void_element)
        ):
            if self._hide_code:
                self._block_structural_line_if_empty()
            if not self._hide_code and not self._hidden_tags and not self._is_content_hidden():
                self._visible_parts.append("\n")
            self._hidden_tags.append(tag)
            return
        if not self._is_content_hidden() and tag in self._BLOCK_TAGS:
            if self._hide_code:
                if tag in {"br", "hr"}:
                    self._structural_line_blocked = True
                else:
                    self._block_tags.append(tag)
            self._visible_parts.append("\n")
            if self._hide_code:
                self._structural_line_has_visible_text = False

    def handle_endtag(self, tag: str) -> None:
        # Track the actual HTML nesting so only a direct summary child can
        # expose the first summary of a closed details element.
        matched_depth = None
        for index in range(len(self._element_stack) - 1, -1, -1):
            if self._element_stack[index] == tag:
                matched_depth = index
                break

        if tag == "summary" and matched_depth is not None:
            for state in reversed(self._details_stack):
                if state["summary_element_depth"] == matched_depth:
                    state["summary_open"] = False
                    state["summary_element_depth"] = None
                    break

        if matched_depth is not None:
            # Closing any ancestor removes details elements nested inside it,
            # including malformed/unclosed descendants. Keep only details
            # states whose opening tag is still an ancestor of the closing tag.
            self._details_stack = [
                state
                for state in self._details_stack
                if state["element_depth"] < matched_depth
            ]
            del self._element_stack[matched_depth:]

        for index in range(len(self._hidden_tags) - 1, -1, -1):
            if self._hidden_tags[index] == tag:
                del self._hidden_tags[index:]
                if self._hide_code:
                    self._block_structural_line_if_empty()
                elif not self._is_content_hidden():
                    self._visible_parts.append("\n")
                return

        if tag in self._BLOCK_TAGS:
            if self._hide_code:
                for index in range(len(self._block_tags) - 1, -1, -1):
                    if self._block_tags[index] == tag:
                        del self._block_tags[index:]
                        break
                self._block_structural_line_if_empty()
                self._structural_line_has_visible_text = False
            elif not self._is_content_hidden():
                self._visible_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._is_content_hidden():
            if self._hide_code:
                for part in re.findall(r"\r\n|\r|\n", data):
                    self._visible_parts.append(part)
                    self._structural_line_blocked = False
                    self._structural_line_has_visible_text = False
            return
        if not self._hide_code:
            self._visible_parts.append(data)
            return
        for part in re.split(r"(\r\n|\r|\n)", data):
            if part in {"\r\n", "\r", "\n"}:
                self._visible_parts.append(part)
                self._structural_line_blocked = False
                self._structural_line_has_visible_text = False
                continue
            if not part:
                continue
            if self._structural_line_blocked or self._block_tags:
                if not self._structural_line_blocked:
                    self._visible_parts.append("\x00")
                self._structural_line_blocked = True
            elif part.strip():
                self._structural_line_has_visible_text = True
            self._visible_parts.append(part)

    def visible_text(self) -> str:
        return "".join(self._visible_parts)


def _markdown_code_span_end(text: str, position: int, delimiter_length: int):
    """Return the matching exact-length backtick run, including across newlines."""
    backtick = chr(96)
    cursor = position
    while cursor < len(text):
        if text[cursor] != backtick:
            cursor += 1
            continue
        run_end = cursor + 1
        while run_end < len(text) and text[run_end] == backtick:
            run_end += 1
        if run_end - cursor == delimiter_length:
            return run_end
        cursor = run_end
    return None


def _markdown_code_span_open_end(text: str, position: int):
    """Return the end and length of an unescaped backtick delimiter run."""
    run_end = position + 1
    while run_end < len(text) and text[run_end] == chr(96):
        run_end += 1
    backslashes = 0
    check = position - 1
    while check >= 0 and text[check] == chr(92):
        backslashes += 1
        check -= 1
    if backslashes % 2:
        return None
    return run_end, run_end - position


def _protect_inline_code_spans_from_block_markup(text: str) -> tuple[str, str]:
    """Prevent HTML-comment/raw-block scanning from interpreting code-span text."""
    sentinel_codepoint = 0xE000
    while chr(sentinel_codepoint) in text:
        sentinel_codepoint += 1
        if sentinel_codepoint > 0xF8FF:
            raise PilotFailure("could not allocate an HTML-safe inline-code sentinel")
    sentinel = chr(sentinel_codepoint)
    backtick = chr(96)
    parts = []
    position = 0
    while position < len(text):
        if text[position] != backtick:
            parts.append(text[position])
            position += 1
            continue
        opening = _markdown_code_span_open_end(text, position)
        if opening is None:
            parts.append(text[position])
            position += 1
            continue
        run_end, delimiter_length = opening
        close_end = _markdown_code_span_end(text, run_end, delimiter_length)
        if close_end is None:
            parts.append(text[position:run_end])
            position = run_end
            continue
        parts.append(text[position:run_end])
        code_text = text[run_end:close_end - delimiter_length]
        parts.append(code_text.replace("<", sentinel))
        parts.append(text[close_end - delimiter_length:close_end])
        position = close_end
    return "".join(parts), sentinel


def _protect_markdown_code_spans_from_html_parsing(text: str) -> str:
    """Keep single- and multi-line code spans visible without parsing literal HTML."""
    backtick = chr(96)
    parts = []
    position = 0
    while position < len(text):
        if text[position] != backtick:
            parts.append(text[position])
            position += 1
            continue
        opening = _markdown_code_span_open_end(text, position)
        if opening is None:
            parts.append(text[position])
            position += 1
            continue
        run_end, delimiter_length = opening
        close_end = _markdown_code_span_end(text, run_end, delimiter_length)
        if close_end is None:
            parts.append(text[position:run_end])
            position = run_end
            continue
        parts.append(text[position:run_end])
        code_text = text[run_end:close_end - delimiter_length]
        parts.append(
            code_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )
        parts.append(text[close_end - delimiter_length:close_end])
        position = close_end
    return "".join(parts)


def _mask_markdown_code_spans_from_structural_checks(text: str) -> str:
    """Mask full code spans while preserving line breaks for heading/task inventories."""
    backtick = chr(96)
    parts = []
    position = 0
    while position < len(text):
        if text[position] != backtick:
            parts.append(text[position])
            position += 1
            continue
        opening = _markdown_code_span_open_end(text, position)
        if opening is None:
            parts.append(text[position])
            position += 1
            continue
        run_end, delimiter_length = opening
        close_end = _markdown_code_span_end(text, run_end, delimiter_length)
        if close_end is None:
            parts.append(text[position:run_end])
            position = run_end
            continue
        span = text[position:close_end]
        if "\r" in span or "\n" in span:
            # Multiline code spans must remain visible to semantic checks but
            # cannot contribute Markdown heading/task structure from their
            # interior lines.
            parts.append(re.sub(r"[^\r\n]", "\x00", span))
        else:
            # Single-line code spans are visible inline content. Preserve them,
            # then escape their literal HTML before feeding the HTML parser.
            parts.append(span)
        position = close_end
    return "".join(parts)


def _strip_markdown_link_destinations(text: str) -> str:
    """Keep rendered link labels but discard non-rendered inline/reference destinations."""
    output = []
    position = 0
    while position < len(text):
        if text[position] == chr(96):
            opening = _markdown_code_span_open_end(text, position)
            if opening is not None:
                run_end, delimiter_length = opening
                close_end = _markdown_code_span_end(text, run_end, delimiter_length)
                if close_end is not None:
                    output.append(text[position:close_end])
                    position = close_end
                    continue

        if text.startswith("](", position):
            preceding_backslashes = 0
            check = position - 1
            while check >= 0 and text[check] == chr(92):
                preceding_backslashes += 1
                check -= 1
            if preceding_backslashes % 2 == 0:
                cursor = position + 2
                nested_parentheses = 0
                angle_destination = False
                escaped = False
                while cursor < len(text):
                    character = text[cursor]
                    if escaped:
                        escaped = False
                    elif character == chr(92):
                        escaped = True
                    elif angle_destination:
                        if character == ">":
                            angle_destination = False
                    elif character == "<" and nested_parentheses == 0:
                        angle_destination = True
                    elif character == "(":
                        nested_parentheses += 1
                    elif character == ")":
                        if nested_parentheses == 0:
                            output.append("]")
                            position = cursor + 1
                            break
                        nested_parentheses -= 1
                    cursor += 1
                else:
                    output.append(text[position])
                    position += 1
                if position == cursor + 1:
                    continue
                continue

        if text[position] == "]":
            preceding_backslashes = 0
            check = position - 1
            while check >= 0 and text[check] == chr(92):
                preceding_backslashes += 1
                check -= 1
            if preceding_backslashes % 2 == 0:
                cursor = position + 1
                while cursor < len(text) and text[cursor] in " \\t":
                    cursor += 1
                if cursor < len(text) and text[cursor] == "[":
                    label_end = cursor + 1
                    escaped = False
                    while label_end < len(text):
                        character = text[label_end]
                        if escaped:
                            escaped = False
                        elif character == chr(92):
                            escaped = True
                        elif character == "]":
                            output.append("]")
                            position = label_end + 1
                            break
                        label_end += 1
                    else:
                        output.append(text[position])
                        position += 1
                    if position == label_end + 1:
                        continue
                    continue

        output.append(text[position])
        position += 1
    return "".join(output)


def _visible_markdown_text_for_semantic_checks(
    raw_text: str,
    *,
    hide_headings: bool = False,
) -> str:
    """Project reader-facing Markdown text, excluding non-rendered content and link targets."""
    visible_lines = _markdown_lines_outside_fenced_blocks(raw_text)
    projected_lines = []
    for line in visible_lines:
        # Reference definitions are metadata, not visible document prose.
        if re.match(r"^ {0,3}\[[^\]]+\]:[ \t]*\S", line):
            continue
        projected_lines.append(line)
    protected = _protect_markdown_code_spans_from_html_parsing("\n".join(projected_lines))
    projected = _strip_markdown_link_destinations(protected)
    parser = _VisibleSemanticHTMLParser(hide_headings=hide_headings)
    parser.feed(projected)
    parser.close()
    return parser.visible_text()


def _visible_markdown_body_text_for_semantic_checks(raw_text: str) -> str:
    """Return visible semantic prose without ATX, Setext or raw-HTML heading content."""
    visible_text = _visible_markdown_text_for_semantic_checks(
        raw_text,
        hide_headings=True,
    )
    lines = visible_text.splitlines()
    heading_lines = set()
    for index in range(len(lines) - 1):
        next_line = lines[index + 1].strip()
        if (
            lines[index].strip()
            and re.fullmatch(r"(?:=+|-{3,})", next_line) is not None
        ):
            heading_lines.update((index, index + 1))

    body_lines = []
    for index, line in enumerate(lines):
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        marker_count = len(stripped) - len(stripped.lstrip("#"))
        is_atx_heading = (
            indent <= 3
            and 1 <= marker_count <= 6
            and marker_count < len(stripped)
            and stripped[marker_count] in " \t"
        )
        if index not in heading_lines and not is_atx_heading:
            body_lines.append(line)
    return "\n".join(body_lines)


def _visible_markdown_lines_for_structural_checks(raw_text):
    """Return Markdown lines after fences, comments, code spans and hidden HTML are removed."""
    markdown_lines = _markdown_lines_outside_fenced_blocks(raw_text)
    markdown_text = "\n".join(markdown_lines)
    masked_code = _mask_markdown_code_spans_from_structural_checks(markdown_text)
    projected = _strip_markdown_link_destinations(masked_code)
    projected = _protect_markdown_code_spans_from_html_parsing(projected)
    parser = _VisibleSemanticHTMLParser(hide_code=True)
    parser.feed(projected)
    parser.close()
    return _markdown_lines_outside_fenced_blocks(parser.visible_text())


def _markdown_bullet_inventory(raw_text):
    """Return exact visible top-level Markdown task bullets."""
    return tuple(
        line for line in _visible_markdown_lines_for_structural_checks(raw_text)
        if line.startswith("- ")
    )


def _markdown_heading_texts(raw_text):
    """Return exact visible ATX Markdown heading titles."""
    headings = set()
    for line in _visible_markdown_lines_for_structural_checks(raw_text):
        stripped = line.lstrip(" ")
        if len(line) - len(stripped) > 3:
            continue
        marker_count = len(stripped) - len(stripped.lstrip("#"))
        if (
            marker_count < 1
            or marker_count > 6
            or marker_count >= len(stripped)
            or stripped[marker_count] not in " \t"
        ):
            continue
        heading_text = stripped[marker_count:].strip()
        heading_text = re.sub(r"[ \t]+#+[ \t]*$", "", heading_text).strip()
        if heading_text:
            headings.add(heading_text)
    return headings


def require_expected_search_content(
    case_label,
    candidate,
    context_pack_items,
    projected_items,
    expected_heading=None,
    expected_bullet_count=None,
    expected_subheadings=None,
    expected_content_terms=None,
    expected_bullets=None,
):
    """Require semantic content on the exact candidate node in E2, B1 and W1."""
    required_subheadings = tuple(expected_subheadings or ())
    required_content_terms = tuple(expected_content_terms or ())
    required_bullets = tuple(expected_bullets or ())
    node_id = getattr(candidate, "node_id", None)
    if not isinstance(node_id, str) or not node_id:
        raise PilotFailure(case_label + ": selected SearchVault result has no Node ID")
    b1_matches = _items_for_node(context_pack_items, node_id)
    w1_matches = _items_for_node(projected_items, node_id)
    if len(b1_matches) != 1 or len(w1_matches) != 1:
        raise PilotFailure(case_label + ": exact selected Node ID is missing from B1 or W1")

    candidate_content_hash = getattr(candidate, "content_hash", None)
    candidate_text = getattr(candidate, "raw_text", None)
    if (
        type(candidate_content_hash) is not str
        or re.fullmatch(r"sha256:[0-9a-f]{64}", candidate_content_hash) is None
    ):
        raise PilotFailure(case_label + ": SearchVault candidate has no canonical content hash")
    if not isinstance(candidate_text, str) or sha256_text(candidate_text) != candidate_content_hash:
        raise PilotFailure(case_label + ": SearchVault result text does not match its content hash")
    for label, item in (
        ("B1 Context Pack", b1_matches[0]),
        ("W1 search projection", w1_matches[0]),
    ):
        item_hash = _projection_item_value(item, "content_hash")
        item_text = _projection_item_value(item, "raw_text")
        if item_hash != candidate_content_hash:
            raise PilotFailure(
                case_label + ": " + label + " content hash does not match the SearchVault candidate"
            )
        if not isinstance(item_text, str) or sha256_text(item_text) != item_hash:
            raise PilotFailure(
                case_label + ": " + label + " raw text does not match its content hash"
            )

    candidate_heading = tuple(getattr(candidate, "heading_path", ()) or ())
    b1_heading = tuple(_projection_item_value(b1_matches[0], "heading_path") or ())
    w1_heading = tuple(_projection_item_value(w1_matches[0], "heading_path") or ())
    if expected_heading is not None:
        for label, heading_path in (
            ("SearchVault result", candidate_heading),
            ("B1 Context Pack", b1_heading),
            ("W1 search projection", w1_heading),
        ):
            if expected_heading not in heading_path:
                raise PilotFailure(
                    case_label + ": " + label + " omitted expected heading " + expected_heading
                )

    candidate_text = getattr(candidate, "raw_text", None)
    b1_text = _projection_item_value(b1_matches[0], "raw_text")
    w1_text = _projection_item_value(w1_matches[0], "raw_text")
    for label, raw_text in (
        ("SearchVault result", candidate_text),
        ("B1 Context Pack", b1_text),
        ("W1 search projection", w1_text),
    ):
        if not isinstance(raw_text, str):
            raise PilotFailure(case_label + ": " + label + " omitted exact source text")

    def bullet_count(raw_text):
        return len(_markdown_bullet_inventory(raw_text))

    if expected_bullet_count is not None:
        for label, raw_text in (
            ("SearchVault result", candidate_text),
            ("B1 Context Pack", b1_text),
            ("W1 search projection", w1_text),
        ):
            actual = bullet_count(raw_text)
            if actual != expected_bullet_count:
                raise PilotFailure(
                    case_label + ": " + label + " expected "
                    + str(expected_bullet_count) + " task bullets, got " + str(actual)
                )

    if required_bullets:
        for label, raw_text in (
            ("SearchVault result", candidate_text),
            ("B1 Context Pack", b1_text),
            ("W1 search projection", w1_text),
        ):
            actual_bullets = _markdown_bullet_inventory(raw_text)
            if actual_bullets != required_bullets:
                raise PilotFailure(
                    case_label + ": " + label
                    + " task bullet inventory does not match the exact expected list"
                )

    heading_sets = (
        ("SearchVault result", _markdown_heading_texts(candidate_text)),
        ("B1 Context Pack", _markdown_heading_texts(b1_text)),
        ("W1 search projection", _markdown_heading_texts(w1_text)),
    )
    for subheading in required_subheadings:
        for label, headings in heading_sets:
            if subheading not in headings:
                raise PilotFailure(
                    case_label + ": " + label
                    + " omitted expected Markdown subheading " + subheading
                )

    for term in required_content_terms:
        folded = term.casefold()
        for label, raw_text in (
            ("SearchVault result", candidate_text),
            ("B1 Context Pack", b1_text),
            ("W1 search projection", w1_text),
        ):
            # Semantic evidence must be visible Markdown, not text hidden in a
            # fenced example or an HTML comment. Reuse the same bounded scanner
            # used for headings and task bullets on every retrieval surface.
            visible_body = _visible_markdown_body_text_for_semantic_checks(raw_text)
            if folded not in visible_body.casefold():
                raise PilotFailure(
                    case_label + ": " + label + " omitted expected visible body content term " + term
                )

    # Only emit aggregate verification metadata. Heading names, subheadings,
    # expected terms and expected bullet text may originate in the real source
    # corpus and must never be copied into Actions logs or step summaries.
    return {
        "heading_depth": len(candidate_heading),
        "task_bullet_count": (
            bullet_count(candidate_text)
            if expected_bullet_count is not None or required_bullets else None
        ),
        "required_subheading_count": len(required_subheadings),
        "exact_task_bullets_verified": bool(required_bullets),
        "verified_content_term_count": len(required_content_terms),
    }


def build_search_vault_payload(spec):
    """Keep structured filters as typed Issue payload fields."""
    payload = {
        "query": spec["query"],
        "task": "Read-only W1 quality pilot " + spec["label"],
        "budget_tokens": spec.get("search_budget_tokens", 6000),
    }
    for field in ("excluded_paths", "literal_line_markers"):
        if field in spec:
            payload[field] = list(spec[field])
    return payload


def verify_structured_search_filter_projection(
    case_label,
    items,
    *,
    excluded_paths=(),
    literal_line_markers=(),
    check_markers=True,
):
    """Fail closed on excluded paths and source nodes without exact task-marker lines."""
    if type(check_markers) is not bool:
        raise PilotFailure(case_label + ": task-marker validation flag must be a boolean")
    if type(excluded_paths) not in (tuple, list):
        raise PilotFailure(case_label + ": excluded paths must be a bounded path list")
    normalized_exclusions = []
    for path in excluded_paths:
        if type(path) is not str or not path:
            raise PilotFailure(case_label + ": excluded paths must contain canonical source paths")
        try:
            validate_canonical_source_path(path)
        except PilotFailure:
            raise PilotFailure(case_label + ": excluded paths must contain canonical source paths") from None
        normalized_exclusions.append(path)
    excluded = frozenset(normalized_exclusions)

    if check_markers:
        if type(literal_line_markers) not in (tuple, list):
            raise PilotFailure(case_label + ": literal task markers must be a list of non-empty strings")
        markers = tuple(literal_line_markers)
        if any(type(marker) is not str or not marker for marker in markers):
            raise PilotFailure(case_label + ": literal task markers must be a list of non-empty strings")
    else:
        markers = ()
    checked = 0
    for item in items:
        source_path = _projection_item_value(item, "source_path")
        raw_text = _projection_item_value(item, "raw_text")
        if type(source_path) is not str or not source_path:
            raise PilotFailure(case_label + ": filtered result has no canonical source path")
        try:
            validate_canonical_source_path(source_path)
        except PilotFailure:
            raise PilotFailure(case_label + ": filtered result has no canonical source path") from None
        if source_path in excluded:
            raise PilotFailure(
                case_label + ": SearchVault returned explicitly excluded path " + source_path
            )
        if markers:
            if not isinstance(raw_text, str):
                raise PilotFailure(case_label + ": task-marker result has no source text")
            from sfra_context_builder.validation import has_literal_task_marker
            if not has_literal_task_marker(raw_text, markers):
                raise PilotFailure(
                    case_label + ": result does not contain any requested literal task marker"
                )
        checked += 1
    return checked


def run_w1_offline_cases(specs, snapshot, runtime, second_runtime, worker_commit_sha):
    """Exercise real W1 Issue parsing, worker, handler and content projection offline."""
    from sfra_context_integrations import ReadSourceService
    from sfra_issue_core import IssueWorkerCore
    from sfra_web_adapter.content_response import (
        project_read_source_result,
        project_search_result,
    )
    from sfra_web_adapter.handler import handle_opened_event, prepare_opened_event
    from sfra_web_adapter.ports import GitHubCommentStatusStore, GitHubIssueReader

    reader, _, search_service, _ = runtime
    reader2 = second_runtime[0]
    read_service = ReadSourceService(reader)
    search_capture = CapturingApplication(search_service, "search", snapshot.ref)
    read_capture = CapturingApplication(read_service, "read", snapshot.ref)
    client = InMemoryIssueClient()
    status_store = GitHubCommentStatusStore(client)
    worker = IssueWorkerCore(
        issue_reader=GitHubIssueReader(client),
        status_store=status_store,
        search_application=search_capture,
        read_source_application=read_capture,
    )

    def invoke(issue_number, operation, payload):
        body = json.dumps(
            {
                "protocol_version": "sfra.issue.v1",
                "request_id": str(uuid.uuid4()),
                "operation": operation,
                "payload": payload,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        client.set_issue(issue_number, body)
        event = {
            "repository": {"full_name": "yeatu/obsidianGP"},
            "sender": {"login": "yeatu"},
            "issue": {
                "number": issue_number,
                "title": "[SFRA] read-only real-materials pilot",
                "body": body,
                "user": {"login": "yeatu"},
            },
        }
        prepared = prepare_opened_event(
            event, event_name="issues", action="opened", comments=client
        )

        def response_projection(requested_operation):
            if requested_operation == "search_vault":
                return project_search_result(search_capture.last_result)
            if requested_operation == "read_source":
                return project_read_source_result(read_capture.last_result)
            raise PilotFailure("W1 requested an unsupported content projection")

        outcome = handle_opened_event(
            event,
            event_name="issues",
            action="opened",
            comments=client,
            worker=worker,
            snapshot=snapshot.ref,
            worker_commit_sha=worker_commit_sha,
            response_projection=response_projection,
            content_snapshot=snapshot,
            prepared=prepared,
        )
        comments = client.comments.get(issue_number, [])
        if len(comments) != 2:
            raise PilotFailure("W1 did not produce exactly STARTED and terminal in-memory comments")
        final_comment = comments[-1]["body"]
        status = status_store.get_status(issue_number)
        if status is None:
            raise PilotFailure("W1 in-memory " + operation + " did not store a typed transport status")
        status_mapping = status.to_mapping()
        if outcome != "COMPLETED" or status.transport_status != "COMPLETED":
            projector_error_type = None
            result_type = (
                type(search_capture.last_result).__name__
                if operation == "search_vault"
                else type(read_capture.last_result).__name__
            )
            try:
                from sfra_issue_core.projector import SafeResultProjector
                SafeResultProjector().project(
                    operation,
                    search_capture.last_result
                    if operation == "search_vault"
                    else read_capture.last_result,
                )
            except Exception as exc:
                projector_error_type = type(exc).__name__
            raise PilotFailure(
                "W1 in-memory " + operation + " outcome was " + str(outcome)
                + "; transport_status=" + str(status.transport_status)
                + "; error_code=" + str(status.error_code)
                + "; status_operation=" + str(status.operation)
                + "; application_error_type=" + str(
                    search_capture.last_error_type
                    if operation == "search_vault" else read_capture.last_error_type
                )
                + "; request_type=" + str(
                    search_capture.last_request_type
                    if operation == "search_vault" else read_capture.last_request_type
                )
                + "; result_snapshot_type=" + str(
                    search_capture.last_result_snapshot_type
                    if operation == "search_vault" else read_capture.last_result_snapshot_type
                )
                + "; result_snapshot_matches=" + str(
                    search_capture.last_result_snapshot_matches
                    if operation == "search_vault" else read_capture.last_result_snapshot_matches
                )
                + "; result_type=" + result_type
                + "; projector_error_type=" + str(projector_error_type)
            )
        status_mapping = status.to_mapping()
        expected_heading = "SFRA transport status v" + str(status.status_schema_version)
        if expected_heading not in final_comment:
            raise PilotFailure("W1 terminal comment omitted its typed status heading")
        projection = extract_json_section(final_comment, "SFRA source content v1")
        if outcome != "COMPLETED" or status_mapping.get("transport_status") != "COMPLETED":
            raise PilotFailure("W1 real-materials operation did not complete")
        if status_mapping.get("result", {}).get("operation") != operation:
            raise PilotFailure("W1 transport status operation does not match the request")
        if len(final_comment.encode("utf-8")) > 60 * 1024:
            raise PilotFailure("W1 in-memory comment exceeded the 60 KiB limit")
        return projection, final_comment

    results = []
    unfiltered_observations = {}
    for index, spec in enumerate(specs):
        set_pilot_diagnostic_context("w1_case", index + 1)
        set_pilot_diagnostic_phase("search_call")
        search_issue_number = 990100 + index * 2
        read_issue_number = search_issue_number + 1
        search_projection, search_comment = invoke(
            search_issue_number,
            "search_vault",
            build_search_vault_payload(spec),
        )
        set_pilot_diagnostic_phase("search_result_validation")
        search_result = search_capture.last_result
        if search_result is None:
            raise PilotFailure(spec["label"] + ": W1 search application returned no result")

        candidate_items = search_result.search.batch.candidates
        included_items = search_result.context_pack.get("Included", [])
        deferred_items = search_result.context_pack.get("Deferred", [])
        projected_items = search_projection.get("items", [])
        if not isinstance(included_items, list) or not isinstance(deferred_items, list):
            raise PilotFailure(spec["label"] + ": B1 Included/Deferred must be arrays")
        excluded_paths = tuple(spec.get("excluded_paths", ()))
        literal_line_markers = tuple(spec.get("literal_line_markers", ()))
        if excluded_paths or literal_line_markers:
            set_pilot_diagnostic_phase("structured_filters")
            sent_request = search_capture.last_request
            if (
                tuple(getattr(sent_request, "excluded_paths", ())) != excluded_paths
                or tuple(getattr(sent_request, "literal_line_markers", ())) != literal_line_markers
            ):
                raise PilotFailure(
                    spec["label"] + ": structured filters were not preserved through the W1 worker"
                )
            candidate_filter_count = verify_structured_search_filter_projection(
                spec["label"] + " SearchVault candidates",
                candidate_items,
                excluded_paths=excluded_paths,
                literal_line_markers=literal_line_markers,
            )
            # Exact path exclusions apply to every included node. Literal
            # task markers apply only to retrieval candidates; B1 may add
            # required parents/dependencies as context, which need not be tasks.
            b1_filter_count = verify_structured_search_filter_projection(
                spec["label"] + " B1 Included",
                included_items,
                excluded_paths=excluded_paths,
                check_markers=False,
            )
            b1_deferred_filter_count = verify_structured_search_filter_projection(
                spec["label"] + " B1 Deferred",
                deferred_items,
                excluded_paths=excluded_paths,
                check_markers=False,
            )
            w1_filter_count = verify_structured_search_filter_projection(
                spec["label"] + " W1 projection",
                projected_items,
                excluded_paths=excluded_paths,
                check_markers=False,
            )
            b1_retrieval_items = _retrieval_candidate_projection_items(included_items)
            w1_retrieval_items = _retrieval_candidate_projection_items(projected_items)
            b1_marker_count = verify_structured_search_filter_projection(
                spec["label"] + " B1 retrieval Included",
                b1_retrieval_items,
                literal_line_markers=literal_line_markers,
            )
            w1_marker_count = verify_structured_search_filter_projection(
                spec["label"] + " W1 retrieval projection",
                w1_retrieval_items,
                literal_line_markers=literal_line_markers,
            )
            excluded_filter_details = (
                _search_diagnostic_details(
                    search_result.search,
                    "excluded_source_path_post_filter_applied",
                )
                if excluded_paths else None
            )
            marker_filter_details = (
                _search_diagnostic_details(
                    search_result.search,
                    "literal_line_marker_post_filter_applied",
                )
                if literal_line_markers else None
            )
            if excluded_paths and excluded_filter_details is None:
                raise PilotFailure(
                    spec["label"] + ": E2 omitted its explicit source-path filter diagnostic"
                )
            if literal_line_markers and marker_filter_details is None:
                raise PilotFailure(
                    spec["label"] + ": E2 omitted its literal task-marker filter diagnostic"
                )
            if literal_line_markers:
                checked_sources = marker_filter_details.get("checked_source_count", 0)
                rejected_sources = marker_filter_details.get("filtered_source_count", 0)
                if (
                    isinstance(checked_sources, bool)
                    or not isinstance(checked_sources, int)
                    or checked_sources < 1
                    or isinstance(rejected_sources, bool)
                    or not isinstance(rejected_sources, int)
                    or rejected_sources < 1
                ):
                    raise PilotFailure(
                        spec["label"] + ": E2 did not demonstrate filtering of any retrieved non-task source"
                    )
            prior_visible_path = None
            prior_marker_visible_path = None
            prior_unfiltered_case = spec.get("prior_unfiltered_case")
            if prior_unfiltered_case is not None:
                if literal_line_markers:
                    prior_marker_visible_path = require_prior_unfiltered_non_task_hit(
                        spec["label"],
                        spec["query"],
                        excluded_paths,
                        prior_unfiltered_case,
                        unfiltered_observations,
                        candidate_items,
                        b1_retrieval_items,
                        w1_retrieval_items,
                    )
                else:
                    prior_visible_path = require_prior_unfiltered_hit(
                        spec["label"],
                        spec["query"],
                        excluded_paths,
                        prior_unfiltered_case,
                        unfiltered_observations,
                    )
            if spec["label"] == "structured-exact-source-exclusion":
                filtered_hits = excluded_filter_details.get("filtered_hit_count", 0)
                if isinstance(filtered_hits, bool) or not isinstance(filtered_hits, int) or filtered_hits < 1:
                    raise PilotFailure(
                        spec["label"] + ": E2 did not confirm removal of the prior matching source hit"
                    )
            snapshot.verify_current()
            if spec.get("filter_only") is True:
                results.append({
                    "case": spec["label"],
                    "matched_path": None,
                    "search_outcome": "COMPLETED",
                    "search_candidate_count": len(candidate_items),
                    "search_batch_complete": bool(search_result.search.batch.complete),
                    "search_truncated_by_limit": bool(
                        getattr(search_result.search.batch, "truncated_by_limit", False)
                    ),
                    "search_scope": "bounded retrieval candidates; filters do not imply corpus-wide completeness",
                    "excluded_paths": list(excluded_paths),
                    "excluded_paths_absent_from_candidates": True,
                    "excluded_paths_absent_from_b1": True,
                    "excluded_paths_absent_from_w1": True,
                    "excluded_paths_absent_from_b1_deferred": True,
                    "excluded_source_filter_prior_visible_on_all_surfaces": (
                        prior_visible_path is not None
                    ),
                    "excluded_source_filter_prior_visible_path": prior_visible_path,
                    "excluded_source_filter_raw_hits_removed": (
                        excluded_filter_details.get("filtered_hit_count")
                        if excluded_filter_details is not None else None
                    ),
                    "literal_line_markers": list(literal_line_markers),
                    "literal_marker_constraint_verified": bool(literal_line_markers),
                    "marker_filter_checked_sources": (
                        marker_filter_details.get("checked_source_count")
                        if marker_filter_details is not None else None
                    ),
                    "marker_filter_rejected_sources": (
                        marker_filter_details.get("filtered_source_count")
                        if marker_filter_details is not None else None
                    ),
                    "marker_match_candidates": (
                        candidate_filter_count if literal_line_markers else None
                    ),
                    "marker_filter_prior_non_task_node_visible_on_all_surfaces": (
                        prior_marker_visible_path is not None
                    ),
                    "marker_filter_prior_non_task_node_path": prior_marker_visible_path,
                    "marker_filter_prior_non_task_node_absent_from_search_candidates": (
                        prior_marker_visible_path is not None
                    ),
                    "marker_filter_prior_non_task_node_absent_from_b1_retrieval_candidates": (
                        prior_marker_visible_path is not None
                    ),
                    "marker_filter_prior_non_task_node_absent_from_w1_retrieval_candidates": (
                        prior_marker_visible_path is not None
                    ),
                    "b1_included_count": len(included_items),
                    "w1_projected_item_count": len(projected_items),
                    "b1_filter_checked_count": b1_filter_count,
                    "b1_deferred_filter_checked_count": b1_deferred_filter_count,
                    "w1_filter_checked_count": w1_filter_count,
                    "b1_retrieval_marker_checked_count": b1_marker_count,
                    "w1_retrieval_marker_checked_count": w1_marker_count,
                    "b1_non_retrieval_context_count": len(included_items) - len(b1_retrieval_items),
                    "w1_non_retrieval_context_count": len(projected_items) - len(w1_retrieval_items),
                    "search_projection_content_status": search_projection.get("content_status"),
                    "read_outcome": "NOT_RUN_FILTER_ONLY",
                    "comments_written_to_github": False,
                    "search_comment_bytes": len(search_comment.encode("utf-8")),
                })
                continue

        set_pilot_diagnostic_phase("candidate_selection")
        candidate, candidate_count = find_candidate(
            search_result.search,
            spec["expected_path"],
            expected_heading=spec.get("expected_heading"),
            expected_content_terms=spec.get("expected_content_terms"),
        )
        set_pilot_diagnostic_phase("e1_resolve")
        address = reader.resolve_current_node(candidate.node_id, snapshot.ref)
        if (
            address.get("status") != "ok"
            or address.get("address", {}).get("content_hash") != candidate.content_hash
        ):
            raise PilotFailure(spec["label"] + ": W1 search target did not resolve through E1")
        set_pilot_diagnostic_phase("e1_document_read")
        document_read = reader.read_scope(
            candidate.node_id, candidate.content_hash, "document", snapshot.ref
        )
        if document_read.get("status") != "ok" or not document_read.get("fragments"):
            raise PilotFailure(spec["label"] + ": W1 target document scope read failed")
        document_fragment = next(
            (item for item in document_read["fragments"] if item.get("role") == "document"),
            document_read["fragments"][0],
        )
        if sha256_text(document_fragment["raw_text"]) != candidate.document_hash:
            raise PilotFailure(spec["label"] + ": W1 target document hash verification failed")

        set_pilot_diagnostic_phase("independent_identity")
        second_address = reader2.resolve_current_node(
            candidate.node_id, reader2.pinned_snapshot.ref
        )
        stable = (
            second_address.get("status") == "ok"
            and second_address.get("address", {}).get("content_hash") == candidate.content_hash
            and second_address.get("address", {}).get("source_path") == candidate.source_path
        )
        if not stable:
            raise PilotFailure(spec["label"] + ": W1 target Node ID changed across independent builds")

        set_pilot_diagnostic_phase("b1_w1_identity")
        included = search_result.context_pack.get("Included", [])
        target_b1_item, target_w1_item = require_target_in_search_pack(
            spec["label"],
            candidate.node_id,
            spec["expected_path"],
            included,
            search_projection.get("items", []),
            search_projection.get("content_status"),
            target_content_hash=candidate.content_hash,
        )
        set_pilot_diagnostic_phase("semantic_body")
        expected_content = require_expected_search_content(
            spec["label"],
            candidate,
            included,
            search_projection.get("items", []),
            expected_heading=spec.get("expected_heading"),
            expected_bullet_count=spec.get("expected_bullet_count"),
            expected_subheadings=spec.get("expected_subheadings"),
            expected_content_terms=spec.get("expected_content_terms"),
            expected_bullets=spec.get("expected_bullets"),
        )
        target_included = [target_b1_item]
        projected_target = [target_w1_item]
        for item in search_projection.get("items", []):
            if sha256_text(item["raw_text"]) != item["content_hash"]:
                raise PilotFailure(spec["label"] + ": W1 search projection failed its content hash")

        set_pilot_diagnostic_phase("w1_read_call")
        read_projection, read_comment = invoke(
            read_issue_number,
            "read_source",
            {
                "node_id": candidate.node_id,
                "expected_hash": candidate.content_hash,
                "scope": "node",
                "budget_tokens": spec.get("read_budget_tokens", 6000),
            },
        )
        set_pilot_diagnostic_phase("w1_read_provenance")
        read_result = read_capture.last_result
        if read_result is None or read_result.status != "ok" or not read_result.fragments:
            raise PilotFailure(spec["label"] + ": W1 read_source did not return verified fragments")
        fragment = read_result.fragments[0]
        if sha256_text(fragment.raw_text) != candidate.content_hash:
            raise PilotFailure(spec["label"] + ": W1 read_source bytes do not match E2 Content Hash")
        if read_projection.get("content_status") != "included" or len(read_projection.get("items", [])) != 1:
            raise PilotFailure(spec["label"] + ": W1 read_source did not publish its bounded verified fragment")
        projected_fragment = read_projection["items"][0]
        if (
            projected_fragment.get("node_id") != candidate.node_id
            or projected_fragment.get("source_path") != spec["expected_path"]
            or tuple(projected_fragment.get("heading_path") or ())
                != tuple(candidate.heading_path or ())
            or projected_fragment.get("content_hash") != candidate.content_hash
            or sha256_text(projected_fragment.get("raw_text", "")) != candidate.content_hash
        ):
            raise PilotFailure(spec["label"] + ": W1 read_source projection provenance mismatch")

        set_pilot_diagnostic_phase("final_provenance")
        identity_hashes = {
            "search": source_identity_sha256(
                candidate.source_path,
                candidate.heading_path,
                candidate.node_id,
                candidate.content_hash,
            ),
            "b1": source_identity_sha256(
                _projection_item_value(target_b1_item, "source_path"),
                _projection_item_value(target_b1_item, "heading_path"),
                _projection_item_value(target_b1_item, "node_id"),
                _projection_item_value(target_b1_item, "content_hash"),
            ),
            "w1": source_identity_sha256(
                _projection_item_value(target_w1_item, "source_path"),
                _projection_item_value(target_w1_item, "heading_path"),
                _projection_item_value(target_w1_item, "node_id"),
                _projection_item_value(target_w1_item, "content_hash"),
            ),
            "read_source": source_identity_sha256(
                projected_fragment.get("source_path"),
                projected_fragment.get("heading_path"),
                projected_fragment.get("node_id"),
                projected_fragment.get("content_hash"),
            ),
        }
        if len(set(identity_hashes.values())) != 1:
            raise PilotFailure(
                spec["label"] + ": source path, heading, Node ID and Content Hash changed across Search/B1/W1/read"
            )
        verified_source_identity_sha256 = identity_hashes["search"]

        snapshot.verify_current()
        selected_identities = _verified_content_identities((candidate,))
        if len(selected_identities) != 1:
            raise PilotFailure(
                spec["label"] + ": selected SearchVault result has no exact verified node identity"
            )
        from sfra_context_builder.validation import has_literal_task_marker
        selected_has_task_marker = has_literal_task_marker(
            candidate.raw_text,
            _PILOT_TASK_MARKERS,
        )
        selected_retrieval_surfaces = (
            _verified_content_identities(candidate_items),
            _verified_content_identities(
                _retrieval_candidate_projection_items(included_items)
            ),
            _verified_content_identities(
                _retrieval_candidate_projection_items(search_projection.get("items", []))
            ),
        )
        if any(selected_identities[0] not in identities for identities in selected_retrieval_surfaces):
            raise PilotFailure(
                spec["label"] + ": selected node is not a verified retrieval candidate on SearchVault, B1 and W1"
            )
        unfiltered_observations[spec["label"]] = {
            "query": spec["query"],
            "selected_content_identity": selected_identities[0],
            "selected_content_has_task_marker": selected_has_task_marker,
            "selected_content_visible_as_retrieval_candidate_on_all_surfaces": True,
            "candidate_paths": _source_paths_from_items(candidate_items),
            "b1_paths": _source_paths_from_items(included_items),
            "w1_paths": _source_paths_from_items(search_projection.get("items", [])),
            "candidate_content_identities": _verified_content_identities(candidate_items),
            "b1_content_identities": _verified_content_identities(included_items),
            "w1_content_identities": _verified_content_identities(search_projection.get("items", [])),
            "w1_content_status": search_projection.get("content_status"),
        }
        results.append({
            "case": spec["label"],
            "target_path": spec["expected_path"],
            "matched_path": candidate.source_path,
            "search_outcome": "COMPLETED",
            "search_candidate_count": candidate_count,
            "target_path_in_b1_included": bool(target_included),
            "target_path_in_w1_search_projection": bool(projected_target),
            "target_node_id_in_b1_included": candidate.node_id,
            "target_node_id_in_w1_search_projection": candidate.node_id,
            "source_identity_sha256": verified_source_identity_sha256,
            "identity_verified_across_search_b1_w1_read": True,
            "expected_search_content": expected_content,
            "search_projection_content_status": search_projection.get("content_status"),
            "search_projection_items": len(search_projection.get("items", [])),
            "read_outcome": "COMPLETED",
            "read_source_status": read_result.status,
            "read_projection_content_status": read_projection["content_status"],
            "read_projection_items": len(read_projection["items"]),
            "read_source_bytes": len(fragment.raw_text.encode("utf-8")),
            "read_source_hash_verified": True,
            "node_read_status": read_result.status,
            "node_bytes": len(fragment.raw_text.encode("utf-8")),
            "document_read_status": document_read["status"],
            "document_bytes": len(document_fragment["raw_text"].encode("utf-8")),
            "document_hash_verified": True,
            "context_pack_status": search_result.context_pack.get("status"),
            "included": len(included),
            "deferred": len(search_result.context_pack.get("Deferred", [])),
            "stable_node_id_on_fresh_build": stable,
            "relevance_tier": candidate.relevance_tier,
            "search_comment_bytes": len(search_comment.encode("utf-8")),
            "read_comment_bytes": len(read_comment.encode("utf-8")),
            "comments_written_to_github": False,
        })

    if any(
        item["comments_written_to_github"] is not False
        for item in results
    ):
        raise PilotFailure("offline W1 test unexpectedly recorded a remote comment write")
    return results


def validate_expected_pilot_source_paths(specs, tracked_markdown_paths):
    """Fail before indexing when a semantic case names no exact source document."""
    tracked_paths = frozenset(tracked_markdown_paths)
    expected_paths = []
    for spec in specs:
        if type(spec) is not dict:
            raise PilotFailure("pilot source specification is malformed")
        expected_path = spec.get("expected_path")
        if expected_path is None:
            continue
        if type(expected_path) is not str:
            raise PilotFailure("pilot expected source path is malformed")
        try:
            validate_canonical_source_path(expected_path)
        except PilotFailure:
            raise PilotFailure("pilot expected source path is not canonical") from None
        expected_paths.append(expected_path)

    if any(path not in tracked_paths for path in expected_paths):
        raise PilotFailure(
            "pilot expected source path is absent from the pinned Markdown inventory"
        )
    return len(expected_paths)


def validate_pinned_markdown_inventory(
    vault_git_root,
    vault_root,
    markdown_files,
    tracked_markdown_paths,
    expected_commit_sha,
):
    """Verify both HEAD and the enumerated paths before reading source text."""
    try:
        initial_head = git(
            vault_git_root,
            "rev-parse",
            "--verify",
            "HEAD^{commit}",
        )
        if initial_head != expected_commit_sha:
            raise PilotFailure(
                "source checkout HEAD differs from the pinned commit before collision scan"
            )
        actual_paths = frozenset(
            Path(item).relative_to(vault_root).as_posix()
            for item in markdown_files
        )
        expected_paths = frozenset(tracked_markdown_paths)
        if (
            len(actual_paths) != len(markdown_files)
            or actual_paths != expected_paths
        ):
            raise PilotFailure(
                "Markdown inventory differs from the pinned source Git tree"
            )
        final_head = git(
            vault_git_root,
            "rev-parse",
            "--verify",
            "HEAD^{commit}",
        )
        if final_head != expected_commit_sha:
            raise PilotFailure(
                "source checkout HEAD changed during Markdown inventory preflight"
            )
    except PilotFailure:
        raise
    except (OSError, ValueError, TypeError):
        raise PilotFailure(
            "Markdown inventory cannot be matched to the pinned source Git tree"
        ) from None



def scan_node_id_collisions(vault_root, markdown_files=None):
    from collections import Counter
    from sfra_indexer import parse_markdown, read_vault_markdown_file, source_address_node_ids
    from sfra_indexer.identity import deterministic_node_id

    namespace = "github:yeatu/obsidianGP@main:ГП"
    colliding_documents = []
    colliding_document_count = 0
    colliding_documents_digest = hashlib.sha256()
    colliding_documents_digest.update(b"sfra-pilot-colliding-documents-v1\\0")
    if markdown_files is None:
        markdown_files = list_markdown_files(vault_root)
    total_nodes = 0
    disambiguated_nodes = 0
    for source_file in markdown_files:
        try:
            relative_path = Path(source_file).relative_to(vault_root).as_posix()
        except (OSError, RuntimeError, TypeError, ValueError):
            raise PilotFailure("source Markdown path is outside the pinned root") from None
        relative_path_bytes = validate_canonical_source_path(relative_path)
        markdown_text = read_vault_markdown_file(vault_root, relative_path)
        if not isinstance(markdown_text, str):
            raise PilotFailure("Markdown reader returned a non-text document")
        markdown_text = str.__str__(markdown_text)
        line_separators = (
            markdown_text.count("\n")
            + markdown_text.count("\r")
            - markdown_text.count("\r\n")
        )
        line_count = line_separators + (
            1 if markdown_text and not markdown_text.endswith(("\n", "\r")) else 0
        )
        if line_count > _MAX_MARKDOWN_LINES_PER_DOCUMENT:
            raise PilotFailure(
                "Markdown document exceeds the configured line-count limit: "
                + relative_path
            )
        parsed = parse_markdown(markdown_text, relative_path)
        # Bound one document independently of the corpus-wide limits before
        # materializing its node list or any per-node identity maps.
        nodes = []
        try:
            for node in parsed.iter_nodes():
                if len(nodes) >= _MAX_NODES_PER_DOCUMENT:
                    raise PilotFailure(
                        "Markdown document exceeds the configured structural-node limit: "
                        + relative_path
                    )
                nodes.append(node)
        except PilotFailure:
            raise
        except Exception:
            raise PilotFailure(
                "Markdown document structural nodes could not be enumerated safely: "
                + relative_path
            ) from None
        base_ids = {
            node.local_key: deterministic_node_id(namespace, node)
            for node in nodes
        }
        if len(base_ids) != len(nodes):
            raise PilotFailure(
                "Markdown document contains duplicate structural-node local keys: "
                + relative_path
            )
        counts = Counter(base_ids.values())
        final_by_key = source_address_node_ids(namespace, parsed)
        if len(final_by_key) != len(nodes):
            raise PilotFailure(
                "full-corpus E1 identity scan did not resolve every document node"
            )
        total_nodes += len(nodes)
        document_has_collisions = False

        for node in nodes:
            base_id = base_ids[node.local_key]
            if counts[base_id] > 1:
                document_has_collisions = True
                disambiguated_nodes += 1
            final_id = final_by_key.get(node.local_key)
            if (
                not isinstance(final_id, str)
                or re.fullmatch(r"node_[0-9a-f]{64}", final_id) is None
            ):
                raise PilotFailure(
                    "full-corpus E1 identity scan produced a malformed final Node ID"
                )

        if document_has_collisions:
            colliding_document_count += 1
            colliding_documents_digest.update(len(relative_path_bytes).to_bytes(8, "big"))
            colliding_documents_digest.update(relative_path_bytes)
            # Keep the report readable for ordinary corpora without retaining
            # one Python string per colliding document in a large corpus.
            if len(colliding_documents) < _MAX_COLLIDING_DOCUMENT_SAMPLES:
                colliding_documents.append(relative_path)

    colliding_documents_digest.update(colliding_document_count.to_bytes(8, "big"))
    return {
        "documents": len(markdown_files),
        "nodes": total_nodes,
        "base_address_duplicate_count": disambiguated_nodes,
        "disambiguated_node_count": disambiguated_nodes,
        # Global final-ID uniqueness is proved by the persisted canonical
        # SQLite partial unique index in load_node_identity_inventory(), not
        # by retaining a corpus-sized Python set in this preflight.
        "colliding_documents": colliding_documents,
        "colliding_document_count": colliding_document_count,
        "colliding_documents_truncated": (
            colliding_document_count > len(colliding_documents)
        ),
        "colliding_documents_sha256": "sha256:" + colliding_documents_digest.hexdigest(),
    }


def source_identity_sha256(
    source_path, heading_path, node_id, content_hash
):
    """Hash the verified source identity tuple without publishing its identifiers."""
    if type(source_path) is not str or not source_path:
        raise PilotFailure("verified source identity is missing its path")
    if type(heading_path) not in (list, tuple) or any(
        type(item) is not str for item in heading_path
    ):
        raise PilotFailure("verified source identity has an invalid heading path")
    if type(node_id) is not str or not node_id:
        raise PilotFailure("verified source identity is missing its Node ID")
    if (
        type(content_hash) is not str
        or re.fullmatch(r"sha256:[0-9a-f]{64}", content_hash) is None
    ):
        raise PilotFailure("verified source identity has an invalid Content Hash")
    identity = {
        "content_hash": content_hash,
        "heading_path": list(heading_path),
        "node_id": node_id,
        "source_path": source_path,
    }
    encoded = json.dumps(
        identity,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256_text(encoded)


_QUERY_REPORT_FIELDS = (
    "case",
    "search_outcome",
    "search_candidate_count",
    "search_batch_complete",
    "search_truncated_by_limit",
    "search_scope",
    "excluded_paths_absent_from_candidates",
    "excluded_paths_absent_from_b1",
    "excluded_paths_absent_from_w1",
    "excluded_paths_absent_from_b1_deferred",
    "excluded_source_filter_prior_visible_on_all_surfaces",
    "excluded_source_filter_raw_hits_removed",
    "literal_marker_constraint_verified",
    "marker_filter_checked_sources",
    "marker_filter_rejected_sources",
    "marker_match_candidates",
    "marker_filter_prior_non_task_node_visible_on_all_surfaces",
    "marker_filter_prior_non_task_node_absent_from_search_candidates",
    "marker_filter_prior_non_task_node_absent_from_b1_retrieval_candidates",
    "marker_filter_prior_non_task_node_absent_from_w1_retrieval_candidates",
    "b1_included_count",
    "w1_projected_item_count",
    "b1_filter_checked_count",
    "b1_deferred_filter_checked_count",
    "w1_filter_checked_count",
    "b1_retrieval_marker_checked_count",
    "w1_retrieval_marker_checked_count",
    "b1_non_retrieval_context_count",
    "w1_non_retrieval_context_count",
    "target_path_in_b1_included",
    "target_path_in_w1_search_projection",
    "source_identity_sha256",
    "identity_verified_across_search_b1_w1_read",
    "expected_search_content",
    "search_projection_content_status",
    "search_projection_items",
    "read_outcome",
    "read_source_status",
    "read_projection_content_status",
    "read_projection_items",
    "read_source_bytes",
    "read_source_hash_verified",
    "node_read_status",
    "node_bytes",
    "document_read_status",
    "document_bytes",
    "document_hash_verified",
    "context_pack_status",
    "included",
    "deferred",
    "stable_node_id_on_fresh_build",
    "relevance_tier",
    "search_comment_bytes",
    "read_comment_bytes",
    "comments_written_to_github",
)


def project_query_case_for_report(item, case_index=1):
    """Allowlist report fields and replace topic labels with neutral case IDs."""
    if type(item) is not dict:
        raise PilotFailure("pilot report case must be an exact dictionary")
    if type(case_index) is not int or case_index < 1:
        raise PilotFailure("pilot report case index must be a positive integer")
    if type(item.get("case")) is not str or not item["case"]:
        raise PilotFailure("pilot report case is missing its internal label")
    projected = {
        key: item[key]
        for key in _QUERY_REPORT_FIELDS
        if key in item and key != "expected_search_content"
    }
    projected["case"] = "case-" + str(case_index).zfill(2)
    expected_content = item.get("expected_search_content")
    if expected_content is not None:
        if type(expected_content) is not dict:
            raise PilotFailure("pilot report semantic evidence must be aggregate metadata")
        allowed_evidence = (
            "heading_depth",
            "task_bullet_count",
            "required_subheading_count",
            "exact_task_bullets_verified",
            "verified_content_term_count",
        )
        projected["expected_search_content"] = {
            key: expected_content[key]
            for key in allowed_evidence
            if key in expected_content
        }
        if len(projected["expected_search_content"]) != len(expected_content):
            raise PilotFailure("pilot report semantic evidence contains non-aggregate fields")
    if item.get("read_outcome") == "COMPLETED":
        digest = item.get("source_identity_sha256")
        if (
            type(digest) is not str
            or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
            or item.get("identity_verified_across_search_b1_w1_read") is not True
        ):
            raise PilotFailure("completed pilot report has no verified source identity digest")
    return projected


def format_query_summary_row(item, case_index=1):
    """Render a neutral case summary without source identifiers."""
    public = project_query_case_for_report(item, case_index)

    def cell(value):
        if value is None:
            return "—"
        return str(value).replace("|", r"\|").replace("\r", " ").replace("\n", " ")

    case = cell(public.get("case", "unknown"))
    if public.get("read_outcome") == "NOT_RUN_FILTER_ONLY":
        filters = []
        if item.get("excluded_paths"):
            filters.append("source-path exclusion")
        if item.get("literal_line_markers"):
            filters.append("task-marker exclusion")
        filter_label = ", ".join(filters) or "filter-only"
        context = (
            filter_label
            + "; B1="
            + str(public.get("b1_included_count", 0))
            + "; W1="
            + str(public.get("w1_projected_item_count", 0))
        )
        return (
            "| " + case + " | filter-only | not run | not run | "
            + cell(context) + " | n/a |"
        )

    required = (
        "node_read_status",
        "document_read_status",
        "context_pack_status",
        "stable_node_id_on_fresh_build",
        "source_identity_sha256",
    )
    if any(key not in public for key in required):
        raise PilotFailure("content pilot result is missing summary fields")
    context = (
        str(public["context_pack_status"])
        + " ("
        + str(public.get("included", 0))
        + " / "
        + str(public.get("deferred", 0))
        + ")"
    )
    search = (
        str(public.get("search_outcome", "unknown"))
        + " ("
        + str(public.get("search_candidate_count", 0))
        + " candidates)"
    )
    return (
        "| " + case
        + " | " + cell(search)
        + " | " + cell(public["node_read_status"])
        + " | " + cell(public["document_read_status"])
        + " | " + cell(context)
        + " | " + cell(public["source_identity_sha256"])
        + " |"
    )


def format_w1_offline_summary_row(item, case_index=1):
    """Render a neutral W1 summary with aggregate values and identity digest."""
    public = project_query_case_for_report(item, case_index)

    def cell(value):
        if value is None:
            return "—"
        return str(value).replace("|", r"\|").replace("\r", " ").replace("\n", " ")

    required = ("case", "search_outcome", "read_outcome", "search_projection_content_status")
    if any(key not in public for key in required):
        raise PilotFailure("W1 offline result is missing summary fields")
    if public["read_outcome"] == "NOT_RUN_FILTER_ONLY":
        read_bytes = "n/a"
        identity_digest = "n/a"
    else:
        read_bytes = public.get("read_source_bytes")
        if isinstance(read_bytes, bool) or not isinstance(read_bytes, int) or read_bytes < 0:
            raise PilotFailure("W1 content result has no valid read-source byte count")
        identity_digest = public["source_identity_sha256"]
    return (
        "| " + cell(public["case"])
        + " | " + cell(public["search_outcome"])
        + " | " + cell(public["read_outcome"])
        + " | " + cell(read_bytes)
        + " | " + cell(public["search_projection_content_status"])
        + " | " + cell(identity_digest)
        + " |"
    )



def count_completed_search_read_pairs(results):
    """Count only W1 cases that completed both search and source read."""
    return sum(
        1
        for item in results
        if (
            item.get("search_outcome") == "COMPLETED"
            and item.get("read_outcome") == "COMPLETED"
        )
    )


def summarize_full_corpus_preflight(collision_scan, first_inventory):
    """Emit aggregate identity evidence without source file names or paths."""
    return {
        "markdown_documents": collision_scan["documents"],
        "structural_nodes": collision_scan["nodes"],
        "base_address_duplicate_count": collision_scan["base_address_duplicate_count"],
        "disambiguated_node_count": collision_scan["disambiguated_node_count"],
        "unresolved_collision_count": (
            collision_scan["nodes"] - first_inventory["unique_node_ids"]
        ),
        "final_unique_node_ids": first_inventory["unique_node_ids"],
        "colliding_document_count": collision_scan["colliding_document_count"],
        "colliding_documents_truncated": collision_scan["colliding_documents_truncated"],
        "colliding_documents_sha256": collision_scan["colliding_documents_sha256"],
    }


def build_pilot_case_specs():
    """Return bounded real-source cases with explicit visible-content evidence."""
    return (
        {
            "label": "crown-role-1944",
            # Both terms are in the same parent list item; child powers are
            # indexed as separate structural nodes and must not be co-required here.
            "query": "формально демонстративной",
            "expected_path": "государство/Государственное и политическое устройство/Магическая реформа (1944).md",
            "expected_heading": "Роль Короны в двойной системе (с 1944 года)",
            "expected_content_terms": ["формально", "демонстративной"],
            "search_budget_tokens": 3000,
        },
        {
            "label": "dumbledore-protector-role-1944",
            # The parent list item states Dumbledore's core powers; the
            # detailed foreign-policy bullet remains a separate child node.
            "query": "полномочия сфокусированы",
            "expected_path": "государство/Государственное и политическое устройство/Магическая реформа (1944).md",
            "expected_heading": "Роль Дамблдора (Защитник Государства) в двойной системе (с 1944 года)",
            "expected_content_terms": ["полномочия", "сфокусированы"],
            "search_budget_tokens": 3000,
        },
        {
            "label": "hogwarts-profile-and-faculties",
            "query": "магический профиль ученика факультетская система распределяющая шляпа",
            "expected_path": "Хоггвартс/Устройство Хогвартса.md",
            "expected_content_terms": ["профиль", "факультет"],
        },
        {
            "label": "structured-exact-source-exclusion",
            "query": "магический профиль ученика факультетская система распределяющая шляпа",
            "excluded_paths": ["Хоггвартс/Устройство Хогвартса.md"],
            "prior_unfiltered_case": "hogwarts-profile-and-faculties",
            "filter_only": True,
            "search_budget_tokens": 4000,
        },
        {
            "label": "harry-potter-character-profile",
            "query": "Гарри Поттер лидерские качества импульсивность страх неудачи",
            "expected_path": "персонажи/ученики/Аристократия/Гарри и Адель Поттер/Гарри Поттер.md",
            "expected_content_terms": ["импульсив", "неудач"],
        },
        {
            "label": "structured-explicit-task-marker-search",
            # Reuse the exact preceding unfiltered result: Harry's profile contains
            # ordinary hyphen bullets but no literal task markers, so the marker
            # filter must remove this same verified Node ID from SearchVault results.
            "query": "Гарри Поттер лидерские качества импульсивность страх неудачи",
            "excluded_paths": [
                "Хоггвартс/Устройство Хогвартса.md",
                "разобрать/Не использовать.md",
            ],
            "literal_line_markers": list(_PILOT_TASK_MARKERS),
            "prior_unfiltered_case": "harry-potter-character-profile",
            "filter_only": True,
            "search_budget_tokens": 4500,
        },
        {
            "label": "postwar-portal-network",
            "query": "портальная сеть Священные маги Великобритания 1944",
            "expected_path": "История/великобритания/Великобритании после 1944.md",
            "expected_content_terms": ["портальн", "священн"],
        },
        {
            "label": "student-memory-intervention-open-questions",
            "query": (
                "Сохраняются ли приобретённые привычки, автоматические реакции и "
                "практические навыки; какой объём учебных знаний остаётся доступен; "
                "нормально ли запоминаются события после пробуждения?"
            ),
            "expected_path": "Хоггвартс/Испытание 1 курс 1 семестр/Состояние учеников.md",
            "expected_heading": "7. Что установлено и что ещё требует решения",
            "expected_content_terms": [
                "приобретённые привычки",
                "практические навыки",
                "учебных знаний",
                "после пробуждения",
            ],
            "search_budget_tokens": 2000,
            "read_budget_tokens": 1200,
        },
        {
            "label": "hogwarts-open-work-register",
            "query": (
                "Открытые вопросы и направления дальнейшей работы: магическая система "
                "и факультеты, Кубок Хогвартса, ученическая экономика, награды и "
                "школьные пространства."
            ),
            "expected_path": "Хоггвартс/Устройство Хогвартса.md",
            "expected_heading": "7. Открытые вопросы и направления дальнейшей работы",
            "expected_bullet_count": 21,
            "expected_bullets": [
                "- Завершить карту соответствия категорий магии факультетам.",
                "- Определить операционный смысл значений татуировки: 0%, 25%, 50%, 75% и 100%.",
                "- Описать процедуру выявления генетической предрасположенности и точность оценки Распределяющей Шляпы.",
                "- Определить, может ли профиль меняться со временем или отражает постоянную генетическую основу, и как показывать поздно проявившиеся способности.",
                "- Определить состав учеников, включаемых в знаменатель средней результативности, и момент фиксации численности.",
                "- Установить критерии сравнения достижений разной сложности.",
                "- Формализовать смешанные достижения, если часть направлений ещё не присвоена ученику.",
                "- Описать процедуру решения аналитика, подтверждение результата и порядок его оспаривания.",
                "- Определить учёт личных очков за не присвоенное направление в отдельном школьном зачёте.",
                "- Формализовать критерии базовой цены, качества, дополнительной полезности и размера выплаты.",
                "- Разработать механизм против фиктивных сделок, повторных выплат и инфляции личных баллов без обязательного фиксированного бюджета.",
                "- Уточнить формулы и параметры скидки, надбавки и школьной компенсации.",
                "- Определить максимальный штраф за плохое исполнение.",
                "- Решить, применять ли возрастной коэффициент к обычным товарам и услугам и как его считать.",
                "- Определить, когда младшему исполнителю требуется подтверждение компетентности.",
                "- Описать подтверждение внешкольных заданий через сов.",
                "- Определить, получают ли факультеты, занявшие места ниже первого, отдельные награды.",
                "- Детализировать сроки и квоты наград только при практической необходимости.",
                "- Уточнить категории доступа к библиотечной информации, не смешивая уровень обучения с допуском к опасной магии.",
                "- Разработать правила пребывания у Запретного леса и на приграничной территории Хогвартса.",
                "- При необходимости определить, как именно работает защита тишины в библиотеке и индивидуальный купол вокруг стола.",
            ],
            "expected_subheadings": [
                "7.1. Магическая система и факультеты",
                "7.2. Кубок",
                "7.3. Ученическая экономика",
                "7.4. Награды и школьные пространства",
            ],
            "search_budget_tokens": 1200,
            "read_budget_tokens": 1200,
        },
    )


def validate_semantic_case_specs(specs):
    """Require each substantive search case to assert visible body content."""
    substantive_count = 0
    for spec in specs:
        if type(spec) is not dict:
            raise PilotFailure("pilot semantic case specification is malformed")
        if spec.get("filter_only") is True:
            continue
        terms = spec.get("expected_content_terms", ())
        bullets = spec.get("expected_bullets", ())
        if type(terms) not in (list, tuple) or type(bullets) not in (list, tuple):
            raise PilotFailure("pilot semantic evidence specification is malformed")
        if any(type(term) is not str or len(term.strip()) < 4 for term in terms):
            raise PilotFailure("pilot semantic content term is malformed")
        if any(type(bullet) is not str or not bullet.strip().startswith("- ") for bullet in bullets):
            raise PilotFailure("pilot semantic content bullet is malformed")
        if not terms and not bullets:
            raise PilotFailure("pilot semantic case has no visible body content assertion")
        substantive_count += 1
    return substantive_count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-git-root", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    args = parser.parse_args()
    set_pilot_diagnostic_context("source_preflight")

    # Preserve the user-supplied path until every ancestor is checked.
    # Resolving first would erase evidence that an input traversed a symlink.
    source_git = resolve_path_without_symlinks(
        args.source_git_root,
        "source Git checkout",
    )
    source_root = resolve_path_without_symlinks(
        args.source_root,
        "source root",
    )
    source_sha = validate_full_commit_sha(os.environ["SFRA_SOURCE_SHA"], "source SHA")
    code_sha = validate_full_commit_sha(os.environ["SFRA_CODE_SHA"], "code SHA")
    run_id = os.environ["SFRA_RUN_ID"]

    code_git = Path.cwd().resolve(strict=True)
    if git(code_git, "rev-parse", "HEAD") != code_sha:
        raise PilotFailure("code checkout differs from pinned code SHA")
    if git(code_git, "remote", "get-url", "origin") not in {
        "https://github.com/yeatu/obsidianGP",
        "https://github.com/yeatu/obsidianGP.git",
    }:
        raise PilotFailure("code origin is not the canonical repository")
    if git(source_git, "rev-parse", "HEAD") != source_sha:
        raise PilotFailure("source checkout differs from pinned base SHA")
    if source_root != source_git / "ГП":
        raise PilotFailure("source root is not the exact ГП subtree")
    if git(source_git, "remote", "get-url", "origin") not in {
        "https://github.com/yeatu/obsidianGP",
        "https://github.com/yeatu/obsidianGP.git",
    }:
        raise PilotFailure("source origin is not the canonical repository")
    if git(source_git, "status", "--porcelain", "--untracked-files=all"):
        raise PilotFailure("source checkout is not clean before the pilot")

    from sfra_web_adapter.ephemeral_snapshot import (
        build_ephemeral_pinned_snapshot,
        _tracked_markdown_inventory,
    )
    from sfra_indexer import get_database_summary

    specs = build_pilot_case_specs()
    validate_semantic_case_specs(specs)

    # Inspect every Markdown file before E1 persistence, then confirm that
    # collision-aware source-address IDs uniquely represent the full tree.
    set_pilot_diagnostic_context("source_inventory")
    markdown_files = list_markdown_files(source_root)
    tracked_markdown = _tracked_markdown_inventory(source_git)
    validate_pinned_markdown_inventory(
        source_git,
        source_root,
        markdown_files,
        tracked_markdown,
        source_sha,
    )
    validate_expected_pilot_source_paths(specs, tracked_markdown)
    set_pilot_diagnostic_context("identity_scan")
    collision_scan = scan_node_id_collisions(source_root, markdown_files)
    if collision_scan["documents"] != len(markdown_files):
        raise PilotFailure("full ГП Markdown source count changed during preflight")
    if git(source_git, "status", "--porcelain", "--untracked-files=all"):
        raise PilotFailure("source checkout changed during full-corpus preflight")

    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="sfra-real-materials-pilot-") as temp:
        root = Path(temp)
        set_pilot_diagnostic_context("snapshot_build_a")
        first = build_ephemeral_pinned_snapshot(
            vault_git_root=source_git, vault_root=source_root,
            workspace_root=root / "build-a", source_commit_sha=source_sha,
            workflow_run_id=run_id + "-a",
            markdown_files=markdown_files,
        )
        set_pilot_diagnostic_context("snapshot_build_b")
        second = build_ephemeral_pinned_snapshot(
            vault_git_root=source_git, vault_root=source_root,
            workspace_root=root / "build-b", source_commit_sha=source_sha,
            workflow_run_id=run_id + "-b",
            markdown_files=markdown_files,
        )
        snapshot, snapshot2 = first.snapshot, second.snapshot
        snapshot.verify_current()
        snapshot2.verify_current()

        set_pilot_diagnostic_context("inventory_validation")
        first_inventory = load_node_identity_inventory(first.index_result.database_path)
        second_inventory = load_node_identity_inventory(second.index_result.database_path)
        if first_inventory != second_inventory:
            raise PilotFailure(
                "independent full-corpus E1 builds produced different "
                "source-path/Node-ID/Content-Hash inventories"
            )
        if (
            first_inventory["node_count"] != collision_scan["nodes"]
            or first_inventory["unique_node_ids"] != first_inventory["node_count"]
        ):
            raise PilotFailure(
                "persisted E1 Node ID index does not prove unique coverage of the full source scan"
            )
        set_pilot_diagnostic_context("source_identity_validation")
        source_verified_node_count = verify_source_node_identity_inventory(
            first.index_result.database_path,
            source_root,
            markdown_files,
        )
        if source_verified_node_count != first_inventory["node_count"]:
            raise PilotFailure(
                "source identity verification does not cover the complete persisted E1 inventory"
            )
        full_corpus_identity_stability = {
            "first_node_count": first_inventory["node_count"],
            "second_node_count": second_inventory["node_count"],
            "unique_node_ids": first_inventory["unique_node_ids"],
            "source_path_node_id_content_hash_inventory_sha256": first_inventory["sha256"],
            "source_path_node_id_content_hash_inventory_matches": True,
            "source_scan_matches_persisted_inventory": True,
            "source_nodes_verified_against_persisted_e1": source_verified_node_count,
        }

        set_pilot_diagnostic_context("runtime_initialization")
        runtime, runtime2 = make_runtime(snapshot), make_runtime(snapshot2)
        counts = get_database_summary(first.index_result.database_path)
        set_pilot_diagnostic_context("w1_execution")
        w1_results = run_w1_offline_cases(
            specs, snapshot, runtime, runtime2, worker_commit_sha=code_sha
        )
        results = w1_results

        set_pilot_diagnostic_context("final_validation")
        snapshot.verify_current()
        snapshot2.verify_current()
        if git(source_git, "rev-parse", "HEAD") != source_sha:
            raise PilotFailure("source HEAD changed during the pilot")
        if git(source_git, "status", "--porcelain", "--untracked-files=all"):
            raise PilotFailure("source checkout changed during the pilot")

        # Capture only stable, non-source-derived metadata before deliberately
        # removing both original workspaces. The recovery build below must not
        # be able to read either prior E1 database or E3 sidecar.
        first_snapshot_metadata = {
            "snapshot_id": snapshot.ref.snapshot_id,
            "manifest_sha256": snapshot.ref.manifest_sha256,
            "database_sha256": sha256_file_streaming(snapshot.database_path),
        }
        second_snapshot_metadata = {
            "snapshot_id": snapshot2.ref.snapshot_id,
            "manifest_sha256": snapshot2.ref.manifest_sha256,
            "database_sha256": sha256_file_streaming(snapshot2.database_path),
        }
        first_index_metadata = {
            "documents_seen": first.index_result.documents_seen,
            "documents_indexed": first.index_result.documents_indexed,
            "documents_skipped": first.index_result.documents_skipped,
            "nodes_saved": first.index_result.nodes_saved,
            "passages_saved": first.index_result.passages_saved,
        }
        first_implementation_metadata = {
            "node_id_strategy": snapshot.manifest.get("node_id_strategy"),
            "node_id_source_identity": snapshot.manifest.get("node_id_source_identity"),
        }

        # Drop all live objects backed by the old workspace before deleting it.
        prior_workspaces = (first.workspace_root, second.workspace_root)
        expected_workspaces = (root / "build-a", root / "build-b")
        for prior_workspace, expected_workspace in zip(
            prior_workspaces, expected_workspaces, strict=True
        ):
            if (
                prior_workspace.resolve() != expected_workspace.resolve()
                or prior_workspace.is_symlink()
                or not prior_workspace.is_dir()
            ):
                raise PilotFailure("a prior disposable workspace failed its path guard")
        del runtime, runtime2, snapshot, snapshot2, first, second
        gc.collect()

        set_pilot_diagnostic_context("recovery_workspace_cleanup")
        for prior_workspace in prior_workspaces:
            shutil.rmtree(prior_workspace)
        if any(workspace.exists() for workspace in prior_workspaces):
            raise PilotFailure("prior disposable workspaces remained available before recovery")

        # Rebuild from the pinned source only, after both earlier workspaces
        # have been removed. This exercises the actual restart/recovery boundary.
        set_pilot_diagnostic_context("recovery_snapshot_build")
        recovered = build_ephemeral_pinned_snapshot(
            vault_git_root=source_git,
            vault_root=source_root,
            workspace_root=root / "recovery",
            source_commit_sha=source_sha,
            workflow_run_id=run_id + "-recovery",
            markdown_files=markdown_files,
        )
        recovered.snapshot.verify_current()
        recovered_inventory = load_node_identity_inventory(
            recovered.index_result.database_path
        )
        if recovered_inventory != first_inventory:
            raise PilotFailure(
                "fresh-workspace recovery produced a different source-path/Node-ID/Content-Hash inventory"
            )
        recovered_source_nodes = verify_source_node_identity_inventory(
            recovered.index_result.database_path,
            source_root,
            markdown_files,
        )
        if recovered_source_nodes != first_inventory["node_count"]:
            raise PilotFailure(
                "fresh-workspace recovery did not verify every persisted E1 source node"
            )
        recovery_metadata = {
            "snapshot_id": recovered.snapshot.ref.snapshot_id,
            "manifest_sha256": recovered.snapshot.ref.manifest_sha256,
            "database_sha256": sha256_file_streaming(recovered.snapshot.database_path),
            "node_count": recovered_inventory["node_count"],
            "inventory_matches_prior_builds": True,
            "source_nodes_verified": recovered_source_nodes,
            "prior_workspaces_unavailable_before_rebuild": True,
        }
        recovery_workspace = recovered.workspace_root
        if git(source_git, "rev-parse", "HEAD") != source_sha:
            raise PilotFailure("source HEAD changed during fresh-workspace recovery")
        if git(source_git, "status", "--porcelain", "--untracked-files=all"):
            raise PilotFailure("source checkout changed during fresh-workspace recovery")

        set_pilot_diagnostic_context("recovery_workspace_cleanup")
        if (
            recovery_workspace.resolve() != (root / "recovery").resolve()
            or recovery_workspace.is_symlink()
            or not recovery_workspace.is_dir()
        ):
            raise PilotFailure("recovery workspace failed its path guard")
        del recovered
        gc.collect()
        shutil.rmtree(recovery_workspace)
        if recovery_workspace.exists():
            raise PilotFailure("fresh recovery workspace cleanup did not complete")
        recovery_metadata["recovery_workspace_removed_after_verification"] = True

        full_corpus_identity_stability["fresh_workspace_recovery"] = {
            "prior_workspaces_unavailable_before_rebuild": True,
            "recovered_node_count": recovered_inventory["node_count"],
            "recovered_inventory_matches_prior_builds": True,
            "recovered_source_nodes_verified": recovered_source_nodes,
            "recovery_workspace_removed_after_verification": True,
        }

        set_pilot_diagnostic_context("report_projection")
        report = {
            "status": "success",
            "full_corpus_preflight": summarize_full_corpus_preflight(
                collision_scan, first_inventory
            ),
            "source": {
                "repository": "yeatu/obsidianGP", "ref": "main", "path": "ГП/",
                "commit_sha": source_sha,
                "documents_seen": first_index_metadata["documents_seen"],
                "documents_indexed": first_index_metadata["documents_indexed"],
                "documents_skipped": first_index_metadata["documents_skipped"],
                "nodes_saved": first_index_metadata["nodes_saved"],
                "passages_saved": first_index_metadata["passages_saved"],
                "active_documents": counts["active_documents"],
                "active_nodes": counts["active_nodes"],
                "passages": counts["passages"],
                "empty_documents": counts["empty_documents"],
            },
            "implementation": {
                "code_commit_sha": code_sha,
                "node_id_strategy": first_implementation_metadata["node_id_strategy"],
                "node_id_source_identity": first_implementation_metadata["node_id_source_identity"],
            },
            "full_corpus_identity_stability": full_corpus_identity_stability,
            "snapshots": {
                "first_id": first_snapshot_metadata["snapshot_id"],
                "second_id": second_snapshot_metadata["snapshot_id"],
                "first_manifest_sha256": first_snapshot_metadata["manifest_sha256"],
                "first_database_sha256": first_snapshot_metadata["database_sha256"],
                "second_manifest_sha256": second_snapshot_metadata["manifest_sha256"],
                "second_database_sha256": second_snapshot_metadata["database_sha256"],
                "fresh_workspace_recovery": recovery_metadata,
            },
            "queries": [
                project_query_case_for_report(item, index)
                for index, item in enumerate(results, start=1)
            ],
            "w1_offline": {
                "network_requests": 0,
                "github_issue_comments_written": 0,
                "completed_search_and_read_pairs": count_completed_search_read_pairs(w1_results),
                "filter_only_search_cases": sum(
                    1 for item in w1_results
                    if item.get("read_outcome") == "NOT_RUN_FILTER_ONLY"
                ),
                "cases": [
                    project_query_case_for_report(item, index)
                    for index, item in enumerate(w1_results, start=1)
                ],
            },
            "read_only": {
                "source_head_unchanged": True,
                "source_checkout_clean": True,
                "source_text_emitted": False,
                "source_or_index_artifact_uploaded": False,
                "temporary_builds_removed_on_exit": True,
            },
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }

    print(json.dumps(report, ensure_ascii=False, indent=2))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        rows = [
            "# SFRA real-materials pilot", "",
            "Source SHA: " + source_sha,
            "Runtime code SHA: " + code_sha,
            "Markdown files indexed: " + str(report["source"]["documents_indexed"]),
            "Structural nodes: " + str(report["source"]["nodes_saved"]),
            "Independent full-corpus identity inventories match: "
                + str(report["full_corpus_identity_stability"]["source_path_node_id_content_hash_inventory_matches"]),
            "Base-address duplicate nodes disambiguated: "
                + str(report["full_corpus_preflight"]["disambiguated_node_count"]),
            "Unresolved Node ID collisions: "
                + str(report["full_corpus_preflight"]["unresolved_collision_count"]),
            "Passages: " + str(report["source"]["passages_saved"]),
            "Elapsed seconds: " + str(report["elapsed_seconds"]), "",
            "| Test | Search candidates | Node read | Document read | Context Pack | Source identity SHA-256 |",
            "|---|---:|---|---|---|---|",
        ]
        for index, item in enumerate(results, start=1):
            rows.append(format_query_summary_row(item, index))
        rows.extend([
            "",
            "## W1 in-memory Issue flow",
            "",
            "| Case | Search | Read source | Read bytes | W1 search content | Source identity SHA-256 |",
            "|---|---|---|---:|---|---|",
        ])
        for index, item in enumerate(w1_results, start=1):
            rows.append(format_w1_offline_summary_row(item, index))
        rows.extend([
            "",
            "W1 ran through the real Issue parser/worker/handler/content projector with "
            "in-memory GitHub REST-shaped ports only; zero network Issue/comment writes.",
            "",
            "Source remained pinned and clean. No source text or index artifact was emitted.",
        ])
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write("\n".join(rows) + "\n")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PilotFailure as exc:
        print(format_failure_report(exc))
        raise SystemExit(1)
    except Exception as exc:
        print(format_failure_report(exc))
        raise SystemExit(1)
