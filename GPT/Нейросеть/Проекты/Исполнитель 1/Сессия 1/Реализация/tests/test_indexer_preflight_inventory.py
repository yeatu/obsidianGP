from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from sfra_indexer import index_vault, read_vault_markdown_file
import sfra_indexer.indexer as indexer


def _write_note(root: Path, relative: str, source: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8", newline="")
    return path


def _index_source_address(root: Path, output: Path, files: list[Path]):
    return index_vault(
        root,
        output,
        node_id_strategy="source-address-v1",
        source_identity="github:yeatu/obsidianGP@main:ГП",
        markdown_files=files,
    )


def test_source_address_indexer_consumes_the_supplied_inventory_without_rglob(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = tmp_path / "ГП"
    vault.mkdir()
    upper = _write_note(vault, "A.md", "# Upper\n")
    lower = _write_note(vault, "a.md", "# Lower\n")
    original_rglob = Path.rglob

    def reject_vault_rescan(path: Path, pattern: str):
        if path == vault:
            raise AssertionError("E1 must consume the preflight inventory, not rescan the Vault")
        return original_rglob(path, pattern)

    monkeypatch.setattr(Path, "rglob", reject_vault_rescan)

    result = _index_source_address(vault, tmp_path / "sidecar", [lower, upper])

    connection = sqlite3.connect(result.database_path)
    try:
        paths = [
            row[0]
            for row in connection.execute(
                "SELECT source_path FROM documents WHERE status='active' ORDER BY document_pk"
            )
        ]
    finally:
        connection.close()

    assert result.documents_seen == 2
    assert result.documents_indexed == 2
    assert paths == ["A.md", "a.md"]


def test_source_address_indexer_rejects_symlinked_inventory_before_sidecar_creation(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "ГП"
    vault.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("# outside\n", encoding="utf-8")
    linked = vault / "linked.md"
    linked.symlink_to(outside)

    sidecar = tmp_path / "sidecar"
    with pytest.raises(ValueError, match="non-regular source file"):
        _index_source_address(vault, sidecar, [linked])

    assert not sidecar.exists()


def test_source_address_indexer_rejects_symlinked_parent_in_inventory(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "ГП"
    vault.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    note = outside / "note.md"
    note.write_text("# outside\n", encoding="utf-8")
    linked_dir = vault / "linked"
    linked_dir.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="unsafe directory"):
        _index_source_address(vault, tmp_path / "sidecar", [linked_dir / "note.md"])


def test_source_address_indexer_preflights_per_document_size_before_sidecar_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = tmp_path / "ГП"
    vault.mkdir()
    note = _write_note(vault, "oversized.md", "# " + ("x" * 32) + "\n")
    monkeypatch.setattr(indexer, "MAX_MARKDOWN_DOCUMENT_BYTES", 16)

    sidecar = tmp_path / "sidecar"
    with pytest.raises(ValueError, match="document exceeds"):
        _index_source_address(vault, sidecar, [note])

    assert not sidecar.exists()


def test_source_address_indexer_preflights_aggregate_bytes_before_sidecar_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = tmp_path / "ГП"
    vault.mkdir()
    first = _write_note(vault, "one.md", "1234")
    second = _write_note(vault, "two.md", "5678")
    monkeypatch.setattr(indexer, "MAX_TOTAL_MARKDOWN_BYTES", 7)

    sidecar = tmp_path / "sidecar"
    with pytest.raises(ValueError, match="source tree exceeds"):
        _index_source_address(vault, sidecar, [first, second])

    assert not sidecar.exists()


def test_source_address_indexer_rejects_duplicate_or_outside_inventory_paths(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "ГП"
    vault.mkdir()
    note = _write_note(vault, "note.md", "# note\n")
    outside = _write_note(tmp_path, "outside.md", "# outside\n")

    with pytest.raises(ValueError, match="duplicate source path"):
        _index_source_address(vault, tmp_path / "duplicate-sidecar", [note, note])

    with pytest.raises(ValueError, match="outside the pinned Vault"):
        _index_source_address(vault, tmp_path / "outside-sidecar", [outside])

def test_source_address_indexer_rejects_file_replacement_after_inventory_preflight(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    vault = tmp_path / "ГП"
    vault.mkdir()
    note = _write_note(vault, "note.md", "# Original\\n")
    original_connect = indexer.connect_database
    mutated = False

    def mutate_after_preflight(path):
        nonlocal mutated
        if not mutated:
            note.write_text("# Replaced after inventory preflight\\n", encoding="utf-8")
            mutated = True
        return original_connect(path)

    monkeypatch.setattr(indexer, "connect_database", mutate_after_preflight)

    with pytest.raises(ValueError, match="source Markdown file could not be read safely"):
        _index_source_address(vault, tmp_path / "sidecar", [note])

    assert mutated is True

def test_source_address_indexer_fails_closed_when_directory_enumeration_is_denied(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    vault = tmp_path / "ГП"
    vault.mkdir()
    original_scandir = indexer.os.scandir

    def denied(path):
        if Path(path) == vault:
            raise PermissionError("synthetic enumeration denial")
        return original_scandir(path)

    monkeypatch.setattr(indexer.os, "scandir", denied)

    with pytest.raises(ValueError, match="source tree could not be inspected safely"):
        index_vault(
            vault,
            tmp_path / "sidecar",
            node_id_strategy="source-address-v1",
            source_identity="github:yeatu/obsidianGP@main:ГП",
        )

    assert not (tmp_path / "sidecar").exists()

def test_legacy_markdown_reader_remains_unbounded_without_explicit_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    note = _write_note(tmp_path, "legacy.md", "one\\r\\ntwo\\r")
    monkeypatch.setattr(indexer, "MAX_MARKDOWN_DOCUMENT_BYTES", 3)

    assert indexer.read_markdown_file(note) == "one\\r\\ntwo\\r"
    with pytest.raises(ValueError, match="configured byte limit"):
        indexer.read_markdown_file(note, max_bytes=3)

def test_source_address_inventory_enforces_entry_limit_while_scanning(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    vault = tmp_path / "ГП"
    vault.mkdir()
    consumed: list[int] = []

    class FakeEntry:
        def __init__(self, index: int) -> None:
            self.name = f"entry-{index}"
            self.path = str(vault / self.name)

    class FakeScan:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            for index in range(10):
                consumed.append(index)
                yield FakeEntry(index)

    monkeypatch.setattr(indexer, "MAX_SOURCE_TREE_ENTRIES", 2)
    monkeypatch.setattr(indexer.os, "scandir", lambda _path: FakeScan())

    with pytest.raises(ValueError, match="configured entry limit"):
        index_vault(
            vault,
            tmp_path / "sidecar",
            node_id_strategy="source-address-v1",
            source_identity="github:yeatu/obsidianGP@main:ГП",
        )

    assert consumed == [0, 1, 2]
    assert not (tmp_path / "sidecar").exists()

def test_rooted_markdown_reader_rejects_parent_symlink_swap_after_preflight(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    vault = tmp_path / "ГП"
    nested = vault / "nested"
    nested.mkdir(parents=True)
    source = _write_note(vault, "nested/note.md", "# In-vault source\\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "note.md").write_text("# Outside source\\n", encoding="utf-8")

    original_open_root = indexer._open_canonical_root

    def swap_parent_then_open(root: Path) -> int:
        nested.rename(vault / "nested-original")
        nested.symlink_to(outside, target_is_directory=True)
        return original_open_root(root)

    monkeypatch.setattr(indexer, "_open_canonical_root", swap_parent_then_open)

    with pytest.raises(ValueError, match="could not be read safely"):
        indexer.read_vault_markdown_file(vault, "nested/note.md")

    assert (vault / "nested-original" / "note.md").read_text(encoding="utf-8") == "# In-vault source\\n"
    assert (outside / "note.md").read_text(encoding="utf-8") == "# Outside source\\n"


def test_rooted_markdown_reader_preserves_line_endings_and_rejects_outside_paths(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "ГП"
    note = _write_note(vault, "note.md", "first\\r\\nsecond\\r")
    outside = _write_note(tmp_path, "outside.md", "outside")

    assert read_vault_markdown_file(vault, "note.md") == "first\\r\\nsecond\\r"
    with pytest.raises(ValueError, match="outside the pinned Vault"):
        indexer.read_vault_markdown_file(vault, outside)

def test_source_address_indexer_bounds_caller_inventory_iteration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    vault = tmp_path / "ГП"
    vault.mkdir()
    consumed: list[int] = []

    def oversized_inventory():
        for index in range(10):
            consumed.append(index)
            yield f"note-{index}.md"

    monkeypatch.setattr(indexer, "MAX_MARKDOWN_DOCUMENTS", 2)
    sidecar = tmp_path / "sidecar"

    with pytest.raises(ValueError, match="Markdown document limit"):
        index_vault(
            vault,
            sidecar,
            node_id_strategy="source-address-v1",
            source_identity="github:yeatu/obsidianGP@main:ГП",
            markdown_files=oversized_inventory(),
        )

    assert consumed == [0, 1, 2]
    assert not sidecar.exists()



@pytest.mark.parametrize("missing_flag", ["O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK"])
def test_bounded_markdown_reader_fails_closed_without_safe_open_flags(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    missing_flag: str,
) -> None:
    note = _write_note(tmp_path, "bounded.md", "# safe\n")
    monkeypatch.setattr(indexer.os, missing_flag, 0)
    opened: list[Path] = []

    def reject_open(path, flags, *args, **kwargs):
        opened.append(Path(path))
        raise AssertionError("unsafe bounded reader must fail before os.open")

    monkeypatch.setattr(indexer.os, "open", reject_open)

    with pytest.raises(ValueError, match="does not support safe bounded"):
        indexer.read_markdown_file(note, max_bytes=64)

    assert opened == []



@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative no-follow operations require POSIX")
def test_bounded_markdown_reader_rejects_symlinked_parent_directory(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "ГП"
    vault.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "note.md").write_text("# outside\n", encoding="utf-8")
    (vault / "nested").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="could not be opened safely"):
        indexer.read_markdown_file(vault / "nested" / "note.md", max_bytes=1024)


@pytest.mark.skipif(os.name != "posix", reason="FIFO substitution test requires POSIX")
def test_bounded_markdown_reader_rejects_fifo_swap_before_fstat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    note = _write_note(tmp_path, "bounded.md", "# original\n")
    if not hasattr(os, "mkfifo") or not hasattr(os, "O_NONBLOCK"):
        pytest.skip("non-blocking FIFO opens are unavailable")

    original_open_beneath = indexer._open_beneath
    replaced = False

    def replace_with_fifo(root_fd: int, components: tuple[str, ...]) -> int:
        nonlocal replaced
        if components[-1] == note.name and not replaced:
            note.unlink()
            os.mkfifo(note)
            replaced = True
        return original_open_beneath(root_fd, components)

    monkeypatch.setattr(indexer, "_open_beneath", replace_with_fifo)

    with pytest.raises(ValueError, match="regular file"):
        indexer.read_markdown_file(note, max_bytes=1024)

    assert replaced is True
