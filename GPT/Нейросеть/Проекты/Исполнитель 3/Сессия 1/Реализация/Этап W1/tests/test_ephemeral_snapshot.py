from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sfra_context_integrations.snapshot import SnapshotBindingError

from sfra_web_adapter.ephemeral_snapshot import (
    EphemeralSnapshotError,
    build_ephemeral_pinned_snapshot,
)


REMOTE = "https://github.com/yeatu/obsidianGP.git"


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def _source_checkout(tmp_path: Path) -> tuple[Path, Path, str]:
    checkout = tmp_path / "repo"
    checkout.mkdir()
    _git_init = subprocess.run(
        ["git", "init", "--initial-branch=main", str(checkout)],
        check=True,
        capture_output=True,
        text=True,
    )
    _git(checkout, "config", "user.name", "SFRA synthetic test")
    _git(checkout, "config", "user.email", "sfra-test@localhost")
    _git(checkout, "remote", "add", "origin", REMOTE)

    source = checkout / "ГП"
    (source / "персонажи").mkdir(parents=True)
    (source / "персонажи" / "Ариана.md").write_text(
        "# Ариана\n\n> [!note] Состояние\n> Синтетическая запись для проверки.\n",
        encoding="utf-8",
        newline="",
    )
    (checkout / "README.md").write_text("Not part of the indexed source scope.\n", encoding="utf-8")
    _git(checkout, "add", "--", "ГП", "README.md")
    _git(checkout, "commit", "--no-gpg-sign", "-m", "Synthetic source fixture")
    return checkout, source, _git(checkout, "rev-parse", "HEAD")


def _build(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)
    result = build_ephemeral_pinned_snapshot(
        vault_git_root=checkout,
        vault_root=source,
        workspace_root=tmp_path / "runner-temp",
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-run-1",
    )
    return checkout, source, source_sha, result


def test_builds_exact_ephemeral_e1_sidecar_and_binds_existing_e3_snapshot(tmp_path: Path):
    checkout, source, source_sha, built = _build(tmp_path)

    assert built.snapshot.ref.vault_commit_sha == source_sha
    assert built.snapshot.manifest["source_repository"] == "yeatu/obsidianGP"
    assert built.snapshot.manifest["vault_ref"] == "main"
    assert built.snapshot.manifest["workflow_run_id"] == "synthetic-run-1"
    assert built.index_result.documents_seen == 1
    assert built.index_result.documents_indexed == 1
    assert Path(built.index_result.database_path).is_relative_to(built.workspace_root)
    assert built.sidecar_root.is_relative_to(built.workspace_root)
    assert built.sidecar_root != checkout / "sfra-state"
    assert _git(built.sidecar_root, "branch", "--show-current") == "sfra-state"
    assert _git(built.sidecar_root, "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
    assert {path.name for path in (built.sidecar_root / "state").iterdir()} == {
        "manifest.json",
        "structure.sqlite3",
    }
    built.snapshot.verify_current()


def test_rejects_a_source_checkout_that_does_not_match_the_supplied_commit(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)
    wrong_sha = "0" * 40 if source_sha != "0" * 40 else "1" * 40

    with pytest.raises(EphemeralSnapshotError, match="HEAD differs"):
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=wrong_sha,
            workflow_run_id="synthetic-run-2",
        )

    assert not (tmp_path / "runner-temp").exists()


def test_rejects_dirty_source_checkout_before_indexing(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)
    (source / "uncommitted.md").write_text("not pinned\n", encoding="utf-8")

    with pytest.raises(EphemeralSnapshotError, match="dirty"):
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-run-3",
        )


def test_rejects_source_symlinks_before_e1_traversal(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)
    target = tmp_path / "outside.md"
    target.write_text("outside source root\n", encoding="utf-8")
    (source / "escape.md").symlink_to(target)
    _git(checkout, "add", "--", "ГП/escape.md")
    _git(checkout, "commit", "--no-gpg-sign", "-m", "Add synthetic source symlink")
    source_sha = _git(checkout, "rev-parse", "HEAD")

    with pytest.raises(EphemeralSnapshotError, match="symlink"):
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-run-4",
        )


def test_pinned_snapshot_detects_temporary_sqlite_tampering(tmp_path: Path):
    _, _, _, built = _build(tmp_path)
    database = built.snapshot.database_path
    database.write_bytes(b"tampered synthetic sqlite")
    with pytest.raises(SnapshotBindingError):
        built.snapshot.verify_current()




def test_pinned_snapshot_detects_temporary_manifest_tampering(tmp_path: Path):
    _, _, _, built = _build(tmp_path)
    manifest = built.snapshot.manifest_path
    manifest.write_text('{"format_version":1,"database":"state/structure.sqlite3"}\n', encoding="utf-8")
    with pytest.raises(SnapshotBindingError):
        built.snapshot.verify_current()

def test_pinned_snapshot_detects_source_head_drift(tmp_path: Path):
    checkout, _, _, built = _build(tmp_path)
    (checkout / "README.md").write_text("new source checkout state\n", encoding="utf-8")
    _git(checkout, "add", "--", "README.md")
    _git(checkout, "commit", "--no-gpg-sign", "-m", "Synthetic source drift")

    with pytest.raises(Exception):
        built.snapshot.verify_current()


def test_rejects_workspace_inside_source_checkout(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)

    with pytest.raises(EphemeralSnapshotError, match="outside"):
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=checkout / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-run-5",
        )
