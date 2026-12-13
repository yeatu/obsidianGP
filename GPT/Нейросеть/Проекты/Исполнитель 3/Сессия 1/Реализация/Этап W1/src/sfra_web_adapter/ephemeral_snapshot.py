"""GitHub-native, per-run E1/E3 snapshot composition for synthetic validation.

The source checkout is immutable and pinned to one exact commit. The E1
SQLite database, manifest and a temporary local sidecar Git commit live only
under the caller-provided runner workspace; nothing is pushed or persisted.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Iterable

_REPOSITORY = "yeatu/obsidianGP"
_SOURCE_REF = "main"
_SOURCE_DIRECTORY = "ГП"
_SOURCE_IDENTITY = "github:yeatu/obsidianGP@main:ГП"
_NODE_ID_STRATEGY = "source-address-v1"
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_MAX_SOURCE_TREE_ENTRIES = 500_000
_MAX_MARKDOWN_DOCUMENTS = 100_000
_MAX_MARKDOWN_DOCUMENT_BYTES = 32 * 1024 * 1024
_MAX_TOTAL_MARKDOWN_BYTES = 2 * 1024 * 1024 * 1024
_ALLOWED_REMOTES = frozenset(
    {
        "https://github.com/yeatu/obsidianGP",
        "https://github.com/yeatu/obsidianGP.git",
        "git@github.com:yeatu/obsidianGP",
        "git@github.com:yeatu/obsidianGP.git",
        "ssh://git@github.com/yeatu/obsidianGP",
        "ssh://git@github.com/yeatu/obsidianGP.git",
    }
)


class EphemeralSnapshotError(ValueError):
    """The exact source checkout or temporary E1/E3 snapshot is invalid."""

    DIAGNOSTIC_CODES = frozenset(
        {
            "EPHEMERAL_SNAPSHOT_ERROR",
            "EPHEMERAL_SOURCE_CHECKOUT_ERROR",
            "EPHEMERAL_WORKSPACE_ERROR",
            "EPHEMERAL_DEPENDENCY_ERROR",
            "EPHEMERAL_E1_INDEX_ERROR",
            "EPHEMERAL_SIDECAR_BUILD_ERROR",
            "EPHEMERAL_E3_BIND_ERROR",
            "EPHEMERAL_FINAL_VERIFY_ERROR",
            "EPHEMERAL_SOURCE_CHECKOUT_PATH_ERROR",
            "EPHEMERAL_SOURCE_PATH_ERROR",
            "EPHEMERAL_SOURCE_GIT_ERROR",
            "EPHEMERAL_SOURCE_COMMIT_ERROR",
            "EPHEMERAL_SOURCE_ORIGIN_ERROR",
            "EPHEMERAL_SOURCE_DIRTY_ERROR",
            "EPHEMERAL_SOURCE_ROOT_ERROR",
            "EPHEMERAL_SOURCE_SYMLINK_ERROR",
            "EPHEMERAL_SOURCE_SPECIAL_FILE_ERROR",
            "EPHEMERAL_SOURCE_TREE_IO_ERROR",
        }
    )

    def __init__(
        self,
        message: str,
        *,
        diagnostic_code: str = "EPHEMERAL_SNAPSHOT_ERROR",
    ) -> None:
        super().__init__(message)
        self.diagnostic_code = (
            diagnostic_code
            if diagnostic_code in self.DIAGNOSTIC_CODES
            else "EPHEMERAL_SNAPSHOT_ERROR"
        )


@dataclass(frozen=True, slots=True)
class EphemeralSnapshotBuild:
    """One request-local, E3-verified snapshot and its temporary build metadata."""

    snapshot: Any
    index_result: Any
    workspace_root: Path
    sidecar_root: Path


def _git(root: Path, *arguments: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *arguments],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise EphemeralSnapshotError("Git snapshot verification failed") from exc
    return result.stdout.strip()


def _validate_source_tree(vault_root: Path) -> tuple[Path, ...]:
    """Reject unsafe entries and return the exact canonical Markdown inventory."""
    if vault_root.is_symlink() or not vault_root.is_dir():
        raise EphemeralSnapshotError(
            "The pinned ГП source root is unavailable",
            diagnostic_code="EPHEMERAL_SOURCE_ROOT_ERROR",
        )
    markdown_files: list[Path] = []
    entry_count = 0
    total_markdown_bytes = 0
    pending = [vault_root]
    while pending:
        directory = pending.pop()
        children = []
        try:
            with os.scandir(directory) as scan:
                for entry in scan:
                    entry_count += 1
                    if entry_count > _MAX_SOURCE_TREE_ENTRIES:
                        raise EphemeralSnapshotError(
                            "The pinned source tree exceeds the configured entry limit",
                            diagnostic_code="EPHEMERAL_SOURCE_TREE_IO_ERROR",
                        )
                    children.append(entry)
        except OSError as exc:
            raise EphemeralSnapshotError(
                "The pinned source tree could not be inspected",
                diagnostic_code="EPHEMERAL_SOURCE_TREE_IO_ERROR",
            ) from exc
        children.sort(key=lambda entry: (entry.name.casefold(), entry.name))
        for entry in children:
            path = Path(entry.path)
            try:
                if entry.is_symlink():
                    raise EphemeralSnapshotError(
                        "The pinned source tree contains a symlink",
                        diagnostic_code="EPHEMERAL_SOURCE_SYMLINK_ERROR",
                    )
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise EphemeralSnapshotError(
                        "The pinned source tree contains a special file",
                        diagnostic_code="EPHEMERAL_SOURCE_SPECIAL_FILE_ERROR",
                    )
                if path.suffix.lower() == ".md":
                    info = entry.stat(follow_symlinks=False)
                    if info.st_size > _MAX_MARKDOWN_DOCUMENT_BYTES:
                        raise EphemeralSnapshotError(
                            "A Markdown document exceeds the configured byte limit",
                            diagnostic_code="EPHEMERAL_SOURCE_TREE_IO_ERROR",
                        )
                    if len(markdown_files) >= _MAX_MARKDOWN_DOCUMENTS:
                        raise EphemeralSnapshotError(
                            "The pinned source tree exceeds the Markdown document limit",
                            diagnostic_code="EPHEMERAL_SOURCE_TREE_IO_ERROR",
                        )
                    markdown_files.append(path)
                    total_markdown_bytes += info.st_size
                    if total_markdown_bytes > _MAX_TOTAL_MARKDOWN_BYTES:
                        raise EphemeralSnapshotError(
                            "The pinned source tree exceeds the configured Markdown byte limit",
                            diagnostic_code="EPHEMERAL_SOURCE_TREE_IO_ERROR",
                        )
            except OSError as exc:
                raise EphemeralSnapshotError(
                    "The pinned source tree changed during inspection",
                    diagnostic_code="EPHEMERAL_SOURCE_TREE_IO_ERROR",
                ) from exc
    markdown_files.sort(key=lambda path: (
        path.relative_to(vault_root).as_posix().casefold(),
        path.relative_to(vault_root).as_posix(),
    ))
    return tuple(markdown_files)


def _reject_symlink_components(
    path: Path,
    *,
    label: str,
    diagnostic_code: str,
) -> None:
    """Reject symlinks anywhere in a path before resolving its components."""
    try:
        if ".." in path.parts:
            raise EphemeralSnapshotError(
                f"{label} contains a parent traversal component",
                diagnostic_code=diagnostic_code,
            )
        candidate = path.absolute()
        for component in (candidate, *candidate.parents):
            if component.is_symlink():
                raise EphemeralSnapshotError(
                    f"{label} contains a symbolic link",
                    diagnostic_code=diagnostic_code,
                )
    except EphemeralSnapshotError:
        raise
    except (OSError, RuntimeError):
        raise EphemeralSnapshotError(
            f"{label} cannot be inspected safely",
            diagnostic_code=diagnostic_code,
        ) from None


def _tracked_markdown_inventory(vault_git_root: Path) -> frozenset[str]:
    """Return Markdown paths present in the exact pinned Git tree.

    Git status intentionally ignores files matched by .gitignore and the
    repository's exclude rules. Those files must not silently enter an index
    whose provenance claims to represent HEAD, so compare the filesystem scan
    with the commit tree itself.
    """
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(vault_git_root),
                "ls-tree",
                "-r",
                "-z",
                "--name-only",
                "HEAD",
                "--",
                f"{_SOURCE_DIRECTORY}/",
            ],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        raise EphemeralSnapshotError(
            "The pinned source Git tree could not be inspected",
            diagnostic_code="EPHEMERAL_SOURCE_GIT_ERROR",
        ) from None

    prefix = os.fsencode(_SOURCE_DIRECTORY) + b"/"
    tracked_markdown: set[str] = set()
    for raw_path in result.stdout.split(bytes((0,))):
        if not raw_path:
            continue
        if not raw_path.startswith(prefix):
            raise EphemeralSnapshotError(
                "The pinned source Git tree returned an unexpected path",
                diagnostic_code="EPHEMERAL_SOURCE_GIT_ERROR",
            )
        relative_path = os.fsdecode(raw_path[len(prefix):])
        if Path(relative_path).suffix.lower() == ".md":
            tracked_markdown.add(relative_path)
    return frozenset(tracked_markdown)


def _validate_checkout(
    vault_git_root: Path,
    vault_root: Path,
    expected_sha: str,
) -> tuple[Path, ...]:
    _reject_symlink_components(
        vault_git_root,
        label="The source Git checkout path",
        diagnostic_code="EPHEMERAL_SOURCE_CHECKOUT_PATH_ERROR",
    )
    if not vault_git_root.is_dir():
        raise EphemeralSnapshotError(
            "The source Git checkout is unavailable",
            diagnostic_code="EPHEMERAL_SOURCE_CHECKOUT_PATH_ERROR",
        )
    _reject_symlink_components(
        vault_root,
        label="The pinned ГП source path",
        diagnostic_code="EPHEMERAL_SOURCE_ROOT_ERROR",
    )
    try:
        checkout = vault_git_root.resolve(strict=True)
        source = vault_root.resolve(strict=True)
        if source != checkout / _SOURCE_DIRECTORY:
            raise EphemeralSnapshotError(
                "Only the exact repository ГП/ subtree may be indexed",
                diagnostic_code="EPHEMERAL_SOURCE_PATH_ERROR",
            )
    except EphemeralSnapshotError:
        raise
    except (OSError, RuntimeError) as exc:
        raise EphemeralSnapshotError(
            "The source checkout paths are invalid",
            diagnostic_code="EPHEMERAL_SOURCE_PATH_ERROR",
        ) from exc

    try:
        actual_sha = _git(checkout, "rev-parse", "--verify", "HEAD^{commit}")
    except Exception as exc:
        raise EphemeralSnapshotError(
            "The source checkout commit could not be verified",
            diagnostic_code="EPHEMERAL_SOURCE_GIT_ERROR",
        ) from exc
    if not _GIT_SHA_RE.fullmatch(actual_sha) or actual_sha != expected_sha:
        raise EphemeralSnapshotError(
            "The source checkout HEAD differs from the pinned commit SHA",
            diagnostic_code="EPHEMERAL_SOURCE_COMMIT_ERROR",
        )

    try:
        remote = _git(checkout, "remote", "get-url", "origin")
    except Exception as exc:
        raise EphemeralSnapshotError(
            "The source checkout origin could not be verified",
            diagnostic_code="EPHEMERAL_SOURCE_GIT_ERROR",
        ) from exc
    if remote not in _ALLOWED_REMOTES:
        raise EphemeralSnapshotError(
            "The source checkout origin is not yeatu/obsidianGP",
            diagnostic_code="EPHEMERAL_SOURCE_ORIGIN_ERROR",
        )

    try:
        dirty = _git(
            checkout,
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--",
            _SOURCE_DIRECTORY,
        )
    except Exception as exc:
        raise EphemeralSnapshotError(
            "The source checkout cleanliness could not be verified",
            diagnostic_code="EPHEMERAL_SOURCE_GIT_ERROR",
        ) from exc
    if dirty:
        raise EphemeralSnapshotError(
            "The pinned source checkout is dirty",
            diagnostic_code="EPHEMERAL_SOURCE_DIRTY_ERROR",
        )
    inventory = _validate_source_tree(source)
    actual_markdown = frozenset(
        path.relative_to(source).as_posix()
        for path in inventory
    )
    tracked_markdown = _tracked_markdown_inventory(checkout)
    if actual_markdown != tracked_markdown:
        raise EphemeralSnapshotError(
            "The Markdown inventory differs from the pinned source Git tree",
            diagnostic_code="EPHEMERAL_SOURCE_TREE_IO_ERROR",
        )
    final_head = _git(checkout, "rev-parse", "--verify", "HEAD^{commit}")
    if final_head != expected_sha:
        raise EphemeralSnapshotError(
            "The source checkout HEAD changed during source preflight",
            diagnostic_code="EPHEMERAL_SOURCE_COMMIT_ERROR",
        )
    return inventory


def _prepare_workspace(workspace_root: Path, vault_git_root: Path) -> Path:
    _reject_symlink_components(
        workspace_root,
        label="The temporary workspace path",
        diagnostic_code="EPHEMERAL_WORKSPACE_ERROR",
    )
    workspace = workspace_root.resolve()
    checkout = vault_git_root.resolve()
    if workspace == checkout or checkout in workspace.parents:
        raise EphemeralSnapshotError("The temporary workspace must be outside the source checkout")
    try:
        if workspace.exists() and any(workspace.iterdir()):
            raise EphemeralSnapshotError("The temporary workspace must be empty")
        workspace.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise EphemeralSnapshotError("The temporary workspace is unavailable") from exc
    return workspace


def build_ephemeral_pinned_snapshot(
    *,
    vault_git_root: str | Path,
    vault_root: str | Path,
    workspace_root: str | Path,
    source_commit_sha: str,
    workflow_run_id: str | int,
    markdown_files: Iterable[str | Path] | None = None,
) -> EphemeralSnapshotBuild:
    """Build a temporary E1 index and bind it through the existing E3 V1 verifier.

    The caller must supply the immutable commit SHA from the GitHub event
    context (never resolve `main` inside this function). The source scope is
    fixed to `yeatu/obsidianGP@main:ГП/`. The temporary sidecar Git commit is
    local to `workspace_root`; this function never pushes or calls a provider.
    """
    if not isinstance(source_commit_sha, str) or not _GIT_SHA_RE.fullmatch(source_commit_sha):
        raise EphemeralSnapshotError("source_commit_sha must be a lowercase 40-character Git SHA")
    if isinstance(workflow_run_id, bool) or not isinstance(workflow_run_id, (str, int)):
        raise EphemeralSnapshotError("workflow_run_id must be a string or integer")
    if not str(workflow_run_id).strip():
        raise EphemeralSnapshotError("workflow_run_id must be non-empty")

    checkout = Path(vault_git_root).expanduser()
    source = Path(vault_root).expanduser()
    workspace_input = Path(workspace_root).expanduser()
    try:
        validated_inventory = _validate_checkout(checkout, source, source_commit_sha)
        if markdown_files is None:
            e1_inventory = validated_inventory
        else:
            normalized_inventory: list[Path] = []
            for item in markdown_files:
                if len(normalized_inventory) >= _MAX_MARKDOWN_DOCUMENTS:
                    raise EphemeralSnapshotError(
                        "The supplied Markdown inventory exceeds the document limit",
                        diagnostic_code="EPHEMERAL_SOURCE_TREE_IO_ERROR",
                    )
                item_path = Path(item)
                normalized_inventory.append(
                    item_path if item_path.is_absolute() else source / item_path
                )
            supplied_inventory = tuple(sorted(
                normalized_inventory,
                key=lambda path: (
                    path.relative_to(source).as_posix().casefold(),
                    path.relative_to(source).as_posix(),
                ),
            ))
            if supplied_inventory != validated_inventory:
                raise EphemeralSnapshotError(
                    "The supplied preflight Markdown inventory differs from the pinned source tree",
                    diagnostic_code="EPHEMERAL_SOURCE_TREE_IO_ERROR",
                )
            e1_inventory = supplied_inventory
    except Exception as exc:
        message = (
            str(exc)
            if isinstance(exc, EphemeralSnapshotError)
            else "The pinned source checkout failed validation"
        )
        diagnostic_code = (
            exc.diagnostic_code
            if isinstance(exc, EphemeralSnapshotError)
            else "EPHEMERAL_SOURCE_CHECKOUT_ERROR"
        )
        raise EphemeralSnapshotError(
            message,
            diagnostic_code=diagnostic_code,
        ) from exc

    try:
        workspace = _prepare_workspace(workspace_input, checkout)
    except Exception as exc:
        message = (
            str(exc)
            if isinstance(exc, EphemeralSnapshotError)
            else "The temporary workspace could not be prepared"
        )
        raise EphemeralSnapshotError(
            message,
            diagnostic_code="EPHEMERAL_WORKSPACE_ERROR",
        ) from exc

    index_root = workspace / "index-build"
    sidecar_root = workspace / "sidecar"
    try:
        from sfra_indexer import index_vault
        from sfra_indexer.state import create_state_snapshot, verify_state_directory
        from sfra_context_integrations import bind_pinned_snapshot
    except ImportError as exc:
        raise EphemeralSnapshotError(
            "The accepted E1 and E3 packages must be installed",
            diagnostic_code="EPHEMERAL_DEPENDENCY_ERROR",
        ) from exc

    try:
        index_result = index_vault(
            source,
            index_root,
            node_id_strategy=_NODE_ID_STRATEGY,
            source_identity=_SOURCE_IDENTITY,
            markdown_files=e1_inventory,
        )
    except Exception as exc:
        raise EphemeralSnapshotError(
            "E1 indexing failed for the pinned source revision",
            diagnostic_code="EPHEMERAL_E1_INDEX_ERROR",
        ) from exc

    try:
        create_state_snapshot(
            index_result.database_path,
            sidecar_root,
            source_repository=_REPOSITORY,
            vault_ref=_SOURCE_REF,
            vault_commit_sha=source_commit_sha,
            workflow_run_id=workflow_run_id,
            node_id_strategy=_NODE_ID_STRATEGY,
            node_id_source_identity=_SOURCE_IDENTITY,
        )
        _git(sidecar_root, "init", "--initial-branch=sfra-state")
        _git(sidecar_root, "config", "user.name", "SFRA ephemeral snapshot")
        _git(sidecar_root, "config", "user.email", "sfra-ephemeral@localhost")
        _git(sidecar_root, "add", "--", "state/manifest.json", "state/structure.sqlite3")
        staged = set(_git(sidecar_root, "diff", "--cached", "--name-only").splitlines())
        if staged != {"state/manifest.json", "state/structure.sqlite3"}:
            raise EphemeralSnapshotError("The temporary sidecar contains an unexpected file set")
        _git(
            sidecar_root,
            "commit",
            "--no-gpg-sign",
            "-m",
            f"Ephemeral E1 snapshot for source {source_commit_sha}",
        )
    except Exception as exc:
        raise EphemeralSnapshotError(
            "The temporary E1 sidecar could not be built locally",
            diagnostic_code="EPHEMERAL_SIDECAR_BUILD_ERROR",
        ) from exc

    def pinned_git_status_reader(root: str | Path) -> str:
        candidate = Path(root).expanduser().resolve(strict=True)
        checkout_root = checkout.resolve(strict=True)
        if candidate == checkout_root:
            return _git(
                candidate,
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--",
                _SOURCE_DIRECTORY,
            )
        return _git(candidate, "status", "--porcelain", "--untracked-files=all")

    try:
        snapshot = bind_pinned_snapshot(
            sidecar_root=sidecar_root,
            vault_git_root=checkout,
            vault_root=source,
            state_verifier=verify_state_directory,
            git_status_reader=pinned_git_status_reader,
            expected_repository=_REPOSITORY,
            expected_sidecar_branch="sfra-state",
        )
        if snapshot.ref.vault_commit_sha != source_commit_sha:
            raise EphemeralSnapshotError("E3 bound a different source commit than requested")
        if snapshot.manifest.get("node_id_strategy") != _NODE_ID_STRATEGY:
            raise EphemeralSnapshotError("E3 manifest does not attest the selected Node ID strategy")
        if snapshot.manifest.get("node_id_source_identity") != _SOURCE_IDENTITY:
            raise EphemeralSnapshotError("E3 manifest does not attest the Node ID source namespace")
        snapshot.verify_current()
    except Exception as exc:
        raise EphemeralSnapshotError(
            "E3 refused the temporary pinned snapshot",
            diagnostic_code="EPHEMERAL_E3_BIND_ERROR",
        ) from exc

    try:
        final_source_sha = _git(
            checkout,
            "rev-parse",
            "--verify",
            "HEAD^{commit}",
        )
        if final_source_sha != source_commit_sha:
            raise EphemeralSnapshotError(
                "The source checkout HEAD changed during temporary indexing",
                diagnostic_code="EPHEMERAL_FINAL_VERIFY_ERROR",
            )
        if _git(
            checkout,
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--",
            _SOURCE_DIRECTORY,
        ):
            raise EphemeralSnapshotError("The source checkout changed during temporary indexing")
        if _git(sidecar_root, "status", "--porcelain", "--untracked-files=all"):
            raise EphemeralSnapshotError("The temporary sidecar is not clean after binding")
    except Exception as exc:
        raise EphemeralSnapshotError(
            "The final temporary snapshot integrity check failed",
            diagnostic_code="EPHEMERAL_FINAL_VERIFY_ERROR",
        ) from exc

    return EphemeralSnapshotBuild(
        snapshot=snapshot,
        index_result=index_result,
        workspace_root=workspace,
        sidecar_root=sidecar_root,
    )
