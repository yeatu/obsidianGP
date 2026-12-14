"""Incremental Vault API for the SFRA structural index."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
from typing import Iterable

from .cloud_index_verifier import (
    MAX_MARKDOWN_DOCUMENTS,
    MAX_MARKDOWN_DOCUMENT_BYTES,
    MAX_TOTAL_MARKDOWN_BYTES,
    MAX_SOURCE_TREE_ENTRIES,
    MAX_SOURCE_PATH_CHARS,
)
from .lookup import (
    _check_fd_path,
    _open_beneath,
    _open_canonical_root,
    _safe_source_components,
    _stat_signature,
)
from .parser import parse_markdown
from .storage import connect_database, mark_document_deleted, save_parsed_document


@dataclass(frozen=True, slots=True)
class IndexResult:
    database_path: str
    documents_seen: int
    documents_indexed: int
    documents_skipped: int
    nodes_saved: int
    passages_saved: int
    empty_documents: int


@dataclass(frozen=True, slots=True)
class _SourceFile:
    path: Path
    relative_path: str
    stat_info: os.stat_result


def _source_inventory(
    vault: Path,
    markdown_files: Iterable[str | Path] | None,
) -> tuple[_SourceFile, ...]:
    """Validate a pinned Markdown inventory and preflight its resource envelope."""
    raw_paths: list[Path] = []
    if markdown_files is None:
        entries = 0
        pending = [vault]
        while pending:
            directory = pending.pop()
            children = []
            try:
                with os.scandir(directory) as scan:
                    for entry in scan:
                        entries += 1
                        if entries > MAX_SOURCE_TREE_ENTRIES:
                            raise ValueError("source tree exceeds the configured entry limit")
                        children.append(entry)
            except OSError as exc:
                raise ValueError("source tree could not be inspected safely") from exc
            children.sort(key=lambda entry: (entry.name.casefold(), entry.name))
            for entry in children:
                path = Path(entry.path)
                try:
                    if entry.is_symlink():
                        raise ValueError("source tree contains a symbolic link")
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        raise ValueError("source tree contains a non-regular entry")
                    if path.suffix.lower() == ".md":
                        if len(raw_paths) >= MAX_MARKDOWN_DOCUMENTS:
                            raise ValueError("source tree exceeds the Markdown document limit")
                        raw_paths.append(path)
                except OSError as exc:
                    raise ValueError("source tree changed during safe enumeration") from exc
    else:
        for item in markdown_files:
            if len(raw_paths) >= MAX_MARKDOWN_DOCUMENTS:
                raise ValueError("source tree exceeds the Markdown document limit")
            raw_paths.append(Path(item))

    if len(raw_paths) > MAX_MARKDOWN_DOCUMENTS:
        raise ValueError("source tree exceeds the Markdown document limit")

    result: list[_SourceFile] = []
    seen: set[str] = set()
    total_bytes = 0
    for supplied_path in raw_paths:
        if ".." in supplied_path.parts:
            raise ValueError("Markdown inventory path contains parent traversal")
        path = supplied_path if supplied_path.is_absolute() else vault / supplied_path
        path = path.absolute()
        try:
            relative = path.relative_to(vault)
        except ValueError as exc:
            raise ValueError("Markdown inventory contains a path outside the pinned Vault") from exc
        if (
            not relative.parts
            or any(part in {"", ".", ".."} for part in relative.parts)
            or len(relative.as_posix()) > MAX_SOURCE_PATH_CHARS
            or path.suffix.lower() != ".md"
        ):
            raise ValueError("Markdown inventory contains a non-canonical source path")
        relative_path = relative.as_posix()
        if relative_path in seen:
            raise ValueError("Markdown inventory contains a duplicate source path")
        seen.add(relative_path)

        parent = vault
        try:
            for component in relative.parts[:-1]:
                parent = parent / component
                parent_info = parent.lstat()
                if stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode):
                    raise ValueError("Markdown inventory traverses an unsafe directory")
            info = path.lstat()
        except OSError as exc:
            raise ValueError("Markdown inventory contains a missing or unreadable file") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ValueError("Markdown inventory contains a non-regular source file")
        if info.st_size > MAX_MARKDOWN_DOCUMENT_BYTES:
            raise ValueError("Markdown document exceeds the configured byte limit")
        total_bytes += info.st_size
        if total_bytes > MAX_TOTAL_MARKDOWN_BYTES:
            raise ValueError("source tree exceeds the configured Markdown byte limit")
        result.append(_SourceFile(path, relative_path, info))

    result.sort(key=lambda item: (item.relative_path.casefold(), item.relative_path))
    return tuple(result)


def _read_source_markdown(
    vault: Path,
    root_fd: int,
    source_file: _SourceFile,
) -> str:
    """Read a preflighted source file through a pinned root with no symlink traversal."""
    descriptor: int | None = None
    try:
        components = _safe_source_components(source_file.relative_path)
        descriptor = _open_beneath(root_fd, components)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("source Markdown file is no longer regular")
        if _stat_signature(before) != _stat_signature(source_file.stat_info):
            raise ValueError("source Markdown file changed after inventory preflight")
        if before.st_size > MAX_MARKDOWN_DOCUMENT_BYTES:
            raise ValueError("Markdown document exceeds the configured byte limit")
        _check_fd_path(descriptor, vault)

        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(
                descriptor,
                min(1024 * 1024, MAX_MARKDOWN_DOCUMENT_BYTES + 1 - total),
            )
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_MARKDOWN_DOCUMENT_BYTES:
                raise ValueError("Markdown document exceeds the configured byte limit")
            chunks.append(chunk)

        after = os.fstat(descriptor)
        if _stat_signature(before) != _stat_signature(after) or total != after.st_size:
            raise ValueError("source Markdown file changed while it was read")
        _check_fd_path(descriptor, vault)

        verify_fd = _open_beneath(root_fd, components)
        try:
            verified = os.fstat(verify_fd)
            if _stat_signature(verified) != _stat_signature(after):
                raise ValueError("source Markdown path changed while it was read")
        finally:
            os.close(verify_fd)
        return b"".join(chunks).decode("utf-8", errors="strict")
    except Exception as exc:
        raise ValueError("source Markdown file could not be read safely") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def read_vault_markdown_file(
    vault_path: str | Path,
    source_path: str | Path,
) -> str:
    """Read one Markdown file beneath a canonical Vault root without following symlinks."""
    raw_vault = Path(vault_path).expanduser()
    if ".." in raw_vault.parts:
        raise ValueError("source Vault path must not contain parent traversal")
    vault_candidate = raw_vault.absolute()
    for component in (vault_candidate, *vault_candidate.parents):
        if component.is_symlink():
            raise ValueError("source Vault path contains a symbolic link")
    vault = vault_candidate.resolve(strict=True)
    inventory = _source_inventory(vault, (source_path,))
    if len(inventory) != 1:
        raise ValueError("exactly one Markdown source path is required")
    root_fd = _open_canonical_root(vault)
    try:
        return _read_source_markdown(vault, root_fd, inventory[0])
    finally:
        os.close(root_fd)


def read_markdown_file(
    path: Path,
    *,
    max_bytes: int | None = None,
) -> str:
    """Read UTF-8 while preserving line endings.

    With no limit, retain the legacy CLI/indexer behavior. Bounded reads walk
    every absolute path component from a pinned filesystem-root descriptor;
    O_NOFOLLOW therefore protects parent directories as well as the final file.
    """
    path = Path(path).expanduser()
    if max_bytes is None:
        with path.open("r", encoding="utf-8", newline="") as handle:
            return handle.read()
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("max_bytes must be a non-negative integer")
    if ".." in path.parts:
        raise ValueError("Markdown source path must not contain parent traversal")

    no_follow_flag = getattr(os, "O_NOFOLLOW", None)
    directory_flag = getattr(os, "O_DIRECTORY", None)
    non_blocking_flag = getattr(os, "O_NONBLOCK", None)
    if (
        os.name != "posix"
        or any(
            isinstance(flag, bool) or not isinstance(flag, int) or flag == 0
            for flag in (no_follow_flag, directory_flag, non_blocking_flag)
        )
    ):
        raise ValueError(
            "platform does not support safe bounded Markdown file opening"
        )

    candidate = path if path.is_absolute() else Path.cwd() / path
    absolute = Path(os.path.abspath(os.fspath(candidate)))
    components = absolute.parts[1:]
    if not components or any(part in {"", ".", ".."} for part in components):
        raise ValueError("Markdown source path is not a canonical absolute file path")

    root_fd: int | None = None
    descriptor: int | None = None
    try:
        # _open_canonical_root walks from / using O_DIRECTORY|O_NOFOLLOW.
        # _open_beneath then pins every parent and the final file with openat.
        root_fd = _open_canonical_root(Path("/"))
        descriptor = _open_beneath(root_fd, components)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Markdown source must be a regular file")
        if before.st_size > max_bytes:
            raise ValueError("Markdown document exceeds the configured byte limit")

        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(descriptor, min(1024 * 1024, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("Markdown document exceeds the configured byte limit")
            chunks.append(chunk)

        after = os.fstat(descriptor)
        if _stat_signature(before) != _stat_signature(after) or total != after.st_size:
            raise ValueError("Markdown source changed while it was read")
        return b"".join(chunks).decode("utf-8", errors="strict")
    except (OSError, NotImplementedError):
        raise ValueError("Markdown source could not be opened safely") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if root_fd is not None:
            os.close(root_fd)


def _file_hash(source: str) -> str:
    return "sha256:" + hashlib.sha256(source.encode("utf-8")).hexdigest()


def index_vault(
    vault_path: str | Path,
    index_dir: str | Path,
    *,
    node_id_strategy: str = "incremental-uuid4-v1",
    source_identity: str | None = None,
    markdown_files: Iterable[str | Path] | None = None,
) -> IndexResult:
    """Index Markdown files into an external SQLite sidecar.

    The default retains the established incremental UUID4 identity behavior.
    Explicit source-address-v1 mode is restricted to a fresh database so it
    cannot be mixed with a persistent incremental Node ID history.
    """
    if node_id_strategy not in {"incremental-uuid4-v1", "source-address-v1"}:
        raise ValueError("Unsupported E1 Node ID strategy")
    if node_id_strategy == "source-address-v1" and (
        not isinstance(source_identity, str)
        or not source_identity.strip()
        or source_identity.strip() != source_identity
    ):
        raise ValueError("source-address-v1 requires canonical source_identity")
    raw_vault = Path(vault_path).expanduser()
    if node_id_strategy == "source-address-v1":
        if ".." in raw_vault.parts:
            raise ValueError("source Vault path must not contain parent traversal")
        vault_candidate = raw_vault.absolute()
        for component in (vault_candidate, *vault_candidate.parents):
            if component.is_symlink():
                raise ValueError("source Vault path contains a symbolic link")
        vault = vault_candidate.resolve(strict=True)
        source_inventory = _source_inventory(vault, markdown_files)
    else:
        if markdown_files is not None:
            raise ValueError("markdown_files is supported only for source-address-v1")
        vault = raw_vault.resolve()
        source_inventory = None
    destination = Path(index_dir).expanduser().resolve()
    if not vault.is_dir():
        raise NotADirectoryError(f"Vault directory does not exist: {vault}")
    if destination == vault or vault in destination.parents:
        raise ValueError("index_dir must be outside the source Vault")

    destination.mkdir(parents=True, exist_ok=True)
    db_path = destination / "structure.sqlite3"
    connection = connect_database(db_path)
    documents_seen = documents_indexed = documents_skipped = 0
    nodes_saved = passages_saved = empty_documents = 0
    active_paths: set[str] = set()
    source_root_fd: int | None = None
    try:
        if source_inventory is not None:
            source_root_fd = _open_canonical_root(vault)
        existing_documents = {
            row["source_path"]: row
            for row in connection.execute(
                "SELECT document_pk, source_path, source_sha256, status FROM documents"
            ).fetchall()
        }
        if node_id_strategy == "source-address-v1" and existing_documents:
            raise ValueError("source-address-v1 requires a fresh E1 index directory")

        files_to_index = (
            source_inventory
            if source_inventory is not None
            else tuple(
                _SourceFile(path, path.relative_to(vault).as_posix(), path.lstat())
                for path in sorted(
                    (item for item in vault.rglob("*") if item.is_file() and item.suffix.lower() == ".md"),
                    key=lambda item: (item.relative_to(vault).as_posix().casefold(), item.relative_to(vault).as_posix()),
                )
            )
        )
        total_source_bytes = 0

        for item in files_to_index:
            path = item.path
            relative_path = item.relative_path
            active_paths.add(relative_path)
            if source_inventory is not None:
                assert source_root_fd is not None
                source = _read_source_markdown(vault, source_root_fd, item)
                total_source_bytes += item.stat_info.st_size
                if total_source_bytes > MAX_TOTAL_MARKDOWN_BYTES:
                    raise ValueError("source tree exceeds the configured Markdown byte limit")
            else:
                source = read_markdown_file(path)
            source_hash = _file_hash(source)
            documents_seen += 1

            previous = existing_documents.get(relative_path)
            if (
                previous is not None
                and previous["status"] == "active"
                and previous["source_sha256"] == source_hash
            ):
                documents_skipped += 1
                continue

            parsed = parse_markdown(source, relative_path)
            save_parsed_document(
                connection,
                parsed,
                source_hash,
                node_id_strategy=node_id_strategy,
                source_identity=source_identity,
                fresh_index=(node_id_strategy == "source-address-v1"),
            )
            documents_indexed += 1
            nodes_saved += sum(1 for _ in parsed.iter_nodes())
            passages_saved += len(parsed.passages)
            if source == "":
                empty_documents += 1

        # Preserve deleted document and node history rather than cascading rows.
        for row in connection.execute(
            "SELECT document_pk, source_path FROM documents WHERE status = 'active'"
        ).fetchall():
            if row["source_path"] not in active_paths:
                mark_document_deleted(connection, int(row["document_pk"]))

        empty_documents = connection.execute(
            "SELECT COUNT(*) FROM documents WHERE status = 'active' AND source_size_bytes = 0"
        ).fetchone()[0]
        connection.commit()
    finally:
        connection.close()
        if source_root_fd is not None:
            os.close(source_root_fd)

    return IndexResult(
        database_path=str(db_path),
        documents_seen=documents_seen,
        documents_indexed=documents_indexed,
        documents_skipped=documents_skipped,
        nodes_saved=nodes_saved,
        passages_saved=passages_saved,
        empty_documents=empty_documents,
    )


def get_database_summary(db_path: str | Path) -> dict[str, int]:
    """Read-only database counters for diagnostics and CLI display."""
    connection = sqlite3.connect(db_path)
    try:
        document_count = connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        active_documents = connection.execute(
            "SELECT COUNT(*) FROM documents WHERE status = 'active'"
        ).fetchone()[0]
        node_count = connection.execute("SELECT COUNT(*) FROM structural_nodes").fetchone()[0]
        active_nodes = connection.execute(
            "SELECT COUNT(*) FROM structural_nodes WHERE status IN ('active','ambiguous') "
            "AND stale_generation IS NULL"
        ).fetchone()[0]
        stale_nodes = connection.execute(
            "SELECT COUNT(*) FROM structural_nodes WHERE status = 'stale'"
        ).fetchone()[0]
        ambiguous_nodes = connection.execute(
            "SELECT COUNT(*) FROM structural_nodes WHERE status = 'ambiguous' "
            "AND stale_generation IS NULL"
        ).fetchone()[0]
        version_count = connection.execute("SELECT COUNT(*) FROM node_versions").fetchone()[0]
        event_count = connection.execute("SELECT COUNT(*) FROM node_match_events").fetchone()[0]
        passage_count = connection.execute("SELECT COUNT(*) FROM passages").fetchone()[0]
        empty_count = connection.execute(
            "SELECT COUNT(*) FROM documents WHERE source_size_bytes = 0 AND status = 'active'"
        ).fetchone()[0]
        return {
            "documents": document_count,
            "active_documents": active_documents,
            "nodes": node_count,
            "active_nodes": active_nodes,
            "stale_nodes": stale_nodes,
            "ambiguous_nodes": ambiguous_nodes,
            "node_versions": version_count,
            "match_events": event_count,
            "passages": passage_count,
            "empty_documents": empty_count,
        }
    finally:
        connection.close()
