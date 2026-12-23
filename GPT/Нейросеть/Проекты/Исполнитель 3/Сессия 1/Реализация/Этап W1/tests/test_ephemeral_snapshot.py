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


def test_builder_reuses_the_callers_preflight_inventory_for_both_e1_builds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    import sfra_indexer

    checkout, source, source_sha = _source_checkout(tmp_path)
    inventory = (source / "персонажи" / "Ариана.md",)
    original_index_vault = sfra_indexer.index_vault
    observed = []

    def capture_inventory(*args, **kwargs):
        observed.append(tuple(kwargs["markdown_files"]))
        return original_index_vault(*args, **kwargs)

    monkeypatch.setattr(sfra_indexer, "index_vault", capture_inventory)
    first = build_ephemeral_pinned_snapshot(
        vault_git_root=checkout,
        vault_root=source,
        workspace_root=tmp_path / "runner-one",
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-inventory-reuse-a",
        markdown_files=inventory,
    )
    second = build_ephemeral_pinned_snapshot(
        vault_git_root=checkout,
        vault_root=source,
        workspace_root=tmp_path / "runner-two",
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-inventory-reuse-b",
        markdown_files=inventory,
    )

    assert observed == [inventory, inventory]
    assert first.index_result.documents_seen == second.index_result.documents_seen == 1
    assert first.index_result.documents_indexed == second.index_result.documents_indexed == 1
    first.snapshot.verify_current()
    second.snapshot.verify_current()


def test_builder_fails_closed_when_source_directory_cannot_be_enumerated(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    import sfra_web_adapter.ephemeral_snapshot as module

    checkout, source, source_sha = _source_checkout(tmp_path)
    original_scandir = module.os.scandir

    def denied(path):
        if Path(path) == source:
            raise PermissionError("synthetic enumeration denial")
        return original_scandir(path)

    monkeypatch.setattr(module.os, "scandir", denied)
    workspace = tmp_path / "runner-denied"

    with pytest.raises(EphemeralSnapshotError, match="could not be inspected"):
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=workspace,
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-enumeration-denial",
        )

    assert not workspace.exists()


def test_builder_rejects_incomplete_caller_inventory_before_workspace_creation(
    tmp_path: Path,
):
    checkout, source, source_sha = _source_checkout(tmp_path)
    workspace = tmp_path / "runner-incomplete"

    with pytest.raises(
        EphemeralSnapshotError,
        match="differs from the pinned source tree",
    ):
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=workspace,
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-incomplete-inventory",
            markdown_files=(),
        )

    assert not workspace.exists()


def test_builder_enforces_entry_limit_before_materializing_directory_listing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    import sfra_web_adapter.ephemeral_snapshot as module

    checkout, source, source_sha = _source_checkout(tmp_path)
    consumed: list[int] = []

    class FakeEntry:
        def __init__(self, index: int) -> None:
            self.name = f"entry-{index}"
            self.path = str(source / self.name)

    class FakeScan:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            for index in range(10):
                consumed.append(index)
                yield FakeEntry(index)

    monkeypatch.setattr(module, "_MAX_SOURCE_TREE_ENTRIES", 2)
    monkeypatch.setattr(module.os, "scandir", lambda _path: FakeScan())
    workspace = tmp_path / "runner-entry-limit"

    with pytest.raises(
        EphemeralSnapshotError,
        match="configured entry limit",
    ):
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=workspace,
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-entry-limit",
        )

    assert consumed == [0, 1, 2]
    assert not workspace.exists()


def test_builder_preflights_markdown_byte_limit_before_workspace_creation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    import sfra_web_adapter.ephemeral_snapshot as module

    checkout, source, source_sha = _source_checkout(tmp_path)
    monkeypatch.setattr(module, "_MAX_MARKDOWN_DOCUMENT_BYTES", 1)
    workspace = tmp_path / "runner-markdown-size"

    with pytest.raises(
        EphemeralSnapshotError,
        match="Markdown document exceeds",
    ):
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=workspace,
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-markdown-size",
        )

    assert not workspace.exists()


def test_builder_bounds_caller_inventory_iteration_before_workspace_creation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    import sfra_web_adapter.ephemeral_snapshot as module

    checkout, source, source_sha = _source_checkout(tmp_path)
    consumed: list[int] = []

    def oversized_inventory():
        for index in range(10):
            consumed.append(index)
            yield source / f"note-{index}.md"

    monkeypatch.setattr(module, "_MAX_MARKDOWN_DOCUMENTS", 2)
    workspace = tmp_path / "runner-inventory-limit"

    with pytest.raises(
        EphemeralSnapshotError,
        match="inventory exceeds the document limit",
    ):
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=workspace,
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-inventory-limit",
            markdown_files=oversized_inventory(),
        )

    assert consumed == [0, 1, 2]
    assert not workspace.exists()


def test_builds_exact_ephemeral_e1_sidecar_and_binds_existing_e3_snapshot(tmp_path: Path):
    checkout, source, source_sha, built = _build(tmp_path)

    assert built.snapshot.ref.vault_commit_sha == source_sha
    assert built.snapshot.manifest["source_repository"] == "yeatu/obsidianGP"
    assert built.snapshot.manifest["vault_ref"] == "main"
    assert built.snapshot.manifest["workflow_run_id"] == "synthetic-run-1"
    assert built.snapshot.manifest["node_id_strategy"] == "source-address-v1"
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

    with pytest.raises(EphemeralSnapshotError, match="HEAD differs") as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=wrong_sha,
            workflow_run_id="synthetic-run-2",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_COMMIT_ERROR"
    assert not (tmp_path / "runner-temp").exists()


def test_rejects_dirty_source_checkout_before_indexing(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)
    (source / "uncommitted.md").write_text("not pinned\n", encoding="utf-8")

    with pytest.raises(EphemeralSnapshotError, match="dirty") as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-run-3",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_DIRTY_ERROR"


def test_runtime_artifacts_outside_source_tree_do_not_fail_pinned_source_validation(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)
    generated = checkout / "GPT" / "runtime-package.egg-info"
    generated.mkdir(parents=True)
    (generated / "PKG-INFO").write_text("synthetic editable install metadata\n", encoding="utf-8")

    built = build_ephemeral_pinned_snapshot(
        vault_git_root=checkout,
        vault_root=source,
        workspace_root=tmp_path / "runner-temp",
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-runtime-artifact",
    )

    assert built.snapshot.ref.vault_commit_sha == source_sha
    assert generated.is_dir()
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all", "--", "ГП") == ""


def test_builder_rejects_ignored_markdown_not_present_in_the_pinned_git_tree(
    tmp_path: Path,
) -> None:
    checkout, source, _ = _source_checkout(tmp_path)
    (checkout / ".gitignore").write_text("/ГП/ignored.md" + chr(10), encoding="utf-8")
    _git(checkout, "add", "--", ".gitignore")
    _git(checkout, "commit", "--no-gpg-sign", "-m", "Ignore synthetic source file")

    ignored_markdown = source / "ignored.md"
    ignored_markdown.write_text("# Ignored local content" + chr(10), encoding="utf-8")
    # Ordinary path-scoped git status reports a clean source tree because the
    # additional Markdown is ignored. The pinned Git tree is still authoritative.
    assert _git(
        checkout,
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--",
        "ГП",
    ) == ""

    workspace = tmp_path / "runner-ignored-source"
    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=workspace,
            source_commit_sha=_git(checkout, "rev-parse", "HEAD"),
            workflow_run_id="synthetic-ignored-markdown",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_TREE_IO_ERROR"
    assert "ignored.md" not in str(captured.value)
    assert not workspace.exists()


def test_rejects_source_symlinks_before_e1_traversal(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)
    target = tmp_path / "outside.md"
    target.write_text("outside source root\n", encoding="utf-8")
    (source / "escape.md").symlink_to(target)
    _git(checkout, "add", "--", "ГП/escape.md")
    _git(checkout, "commit", "--no-gpg-sign", "-m", "Add synthetic source symlink")
    source_sha = _git(checkout, "rev-parse", "HEAD")

    with pytest.raises(EphemeralSnapshotError, match="symlink") as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-run-4",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_SYMLINK_ERROR"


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

def test_builder_rejects_source_head_drift_during_temporary_indexing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    import sfra_context_integrations

    checkout, source, source_sha = _source_checkout(tmp_path)

    def drift_source_before_final_check(*_args, **_kwargs):
        (checkout / "README.md").write_text(
            "changed outside the indexed source scope" + chr(10),
            encoding="utf-8",
        )
        _git(checkout, "add", "--", "README.md")
        _git(checkout, "commit", "--no-gpg-sign", "-m", "Drift source HEAD")
        return SimpleNamespace(
            ref=SimpleNamespace(vault_commit_sha=source_sha),
            manifest={
                "node_id_strategy": "source-address-v1",
                "node_id_source_identity": "github:yeatu/obsidianGP@main:ГП",
            },
            verify_current=lambda: None,
        )

    monkeypatch.setattr(
        sfra_context_integrations,
        "bind_pinned_snapshot",
        drift_source_before_final_check,
    )

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-head-drift",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-head-drift-during-build",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_FINAL_VERIFY_ERROR"


def test_pinned_snapshot_detects_source_head_drift(tmp_path: Path):
    checkout, _, _, built = _build(tmp_path)
    (checkout / "README.md").write_text("new source checkout state\n", encoding="utf-8")
    _git(checkout, "add", "--", "README.md")
    _git(checkout, "commit", "--no-gpg-sign", "-m", "Synthetic source drift")

    with pytest.raises(Exception):
        built.snapshot.verify_current()


def test_rejects_workspace_with_symlinked_parent_before_creation(
    tmp_path: Path,
) -> None:
    checkout, source, source_sha = _source_checkout(tmp_path)
    workspace_target = tmp_path / "workspace-target"
    workspace_target.mkdir()
    linked_parent = tmp_path / "workspace-link"
    linked_parent.symlink_to(workspace_target, target_is_directory=True)
    workspace = linked_parent / "runner-temp"

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=workspace,
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-workspace-parent-symlink",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_WORKSPACE_ERROR"
    assert not (workspace_target / "runner-temp").exists()


def test_rejects_workspace_inside_source_checkout(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)

    with pytest.raises(EphemeralSnapshotError, match="outside") as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=checkout / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-run-5",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_WORKSPACE_ERROR"



def _tree_fingerprint(root: Path) -> dict[str, tuple[int, str]]:
    import hashlib

    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise AssertionError("synthetic snapshot tree unexpectedly contains a symlink")
        if path.is_file():
            raw = path.read_bytes()
            files[path.relative_to(root).as_posix()] = (
                len(raw),
                hashlib.sha256(raw).hexdigest(),
            )
    return files


def test_ephemeral_pinned_snapshot_composes_through_real_e1_e2_e3_b1_v21_and_w1(tmp_path: Path):
    from types import SimpleNamespace

    from sfra_indexer import read_source_scope, resolve_current_node
    from sfra_search.runtime import search_structural_database
    from sfra_context_builder import ContextBuilder, TiktokenCounter, parse_search_request
    from sfra_context_integrations import (
        ContextIntegrationPipeline,
        E1DependencyResolver,
        E1SourceReader,
        E2SearchAdapter,
        ReadSourceRequest,
        ReadSourceService,
        SearchVaultService,
    )
    from sfra_web_adapter.content_response import (
        project_read_source_result,
        project_search_result,
    )

    checkout, source, source_sha, built = _build(tmp_path)
    snapshot = built.snapshot
    token_counter = TiktokenCounter("o200k_base")
    source_api = SimpleNamespace(
        read_source_scope=read_source_scope,
        resolve_current_node=resolve_current_node,
    )

    source_reader = E1SourceReader(source_api, snapshot, token_counter)
    search_adapter = E2SearchAdapter(
        snapshot,
        source_reader,
        search_call=search_structural_database,
        search_limit=20,
    )
    dependency_resolver = E1DependencyResolver(source_reader)
    pipeline = ContextIntegrationPipeline(
        pinned_snapshot=snapshot,
        search_adapter=search_adapter,
        context_builder=ContextBuilder(token_counter),
        source_reader=source_reader,
        dependency_resolver=dependency_resolver,
    )
    search_service = SearchVaultService(pipeline)
    read_service = ReadSourceService(source_reader)

    request = parse_search_request({
        "query": "Синтетическая запись для проверки",
        "task": "Verify ephemeral source through existing SFRA application services",
        "budget_tokens": 3000,
    })

    source_before = _tree_fingerprint(source)
    sidecar_before = _tree_fingerprint(built.sidecar_root)
    search_result = search_service.search(request)

    assert search_result.snapshot == snapshot.ref
    assert pipeline._pinned is snapshot
    assert search_adapter.pinned_snapshot is snapshot
    assert source_reader.pinned_snapshot is snapshot
    assert search_adapter.source_reader is source_reader
    assert pipeline._source_reader is source_reader
    assert search_service._pipeline is pipeline

    candidates = search_result.search.batch.candidates
    assert candidates, "E2 must find the exact synthetic source through the ephemeral E1 database"
    candidate = candidates[0]
    assert candidate.node_id
    assert candidate.content_hash.startswith("sha256:")
    assert "Синтетическая запись" in candidate.raw_text
    assert search_result.context_pack["Included"]
    included = search_result.context_pack["Included"]
    assert any(
        item["node_id"] == candidate.node_id
        and item["content_hash"] == candidate.content_hash
        for item in included
    )

    search_projection = project_search_result(search_result)
    assert search_projection["snapshot_id"] == snapshot.ref.snapshot_id
    assert search_projection["source_revision"] == {
        "kind": "git_commit",
        "commit_sha": source_sha,
    }
    assert search_projection["content_status"] == "included"
    assert any(
        item["node_id"] == candidate.node_id
        and item["raw_text"] == candidate.raw_text
        for item in search_projection["items"]
    )

    read_result = read_service.read(ReadSourceRequest(
        node_id=candidate.node_id,
        expected_hash=candidate.content_hash,
        scope="node",
        snapshot=snapshot.ref,
    ))
    assert read_result.status == "ok"
    assert read_result.snapshot_id == snapshot.ref.snapshot_id
    assert read_service.pinned_snapshot == snapshot.ref
    assert read_service._source_reader is source_reader
    assert read_result.fragments
    assert any(
        fragment.node_id == candidate.node_id
        and fragment.content_hash == candidate.content_hash
        and fragment.raw_text == candidate.raw_text
        for fragment in read_result.fragments
    )

    read_projection = project_read_source_result(read_result)
    assert read_projection["snapshot_id"] == snapshot.ref.snapshot_id
    assert read_projection["source_revision"] == {
        "kind": "git_commit",
        "commit_sha": source_sha,
    }
    assert read_projection["content_status"] == "included"
    assert read_projection["items"][0]["node_id"] == candidate.node_id
    assert read_projection["items"][0]["content_hash"] == candidate.content_hash
    assert read_projection["items"][0]["raw_text"] == candidate.raw_text

    snapshot.verify_current()
    assert _tree_fingerprint(source) == source_before
    assert _tree_fingerprint(built.sidecar_root) == sidecar_before
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(built.sidecar_root, "status", "--porcelain", "--untracked-files=all") == ""



def test_ephemeral_w1_composition_processes_issues_sequentially_on_one_pinned_snapshot(tmp_path: Path):
    import json

    from sfra_issue_core import InMemoryTransportStatusStore, IssueRecord, TransportStatusV2
    from sfra_web_adapter.composition import build_ephemeral_w1_composition

    worker_sha = "d" * 40
    issues = {}

    class FakeIssueReader:
        def read_issue(self, issue_number: int):
            return issues[issue_number]

    def issue_record(number: int, operation: str, payload: dict, request_id: str) -> IssueRecord:
        body = json.dumps({
            "protocol_version": "sfra.issue.v1",
            "request_id": request_id,
            "operation": operation,
            "payload": payload,
        }, ensure_ascii=False, separators=(",", ":"))
        return IssueRecord(
            number=number,
            title=f"[SFRA] synthetic {operation}",
            repository_full_name="yeatu/obsidianGP",
            author_login="yeatu",
            body=body,
            is_pull_request=False,
        )

    checkout, source, source_sha = _source_checkout(tmp_path)
    composition = build_ephemeral_w1_composition(
        vault_git_root=str(checkout),
        vault_root=str(source),
        workspace_root=str(tmp_path / "runner-temp"),
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-v22-runner",
        worker_commit_sha=worker_sha,
        issue_reader=FakeIssueReader(),
        status_store=InMemoryTransportStatusStore(),
        search_limit=20,
    )

    issues[501] = issue_record(
        501,
        "search_vault",
        {"query": "Синтетическая запись для проверки", "budget_tokens": 3000},
        "b9d6d108-b1e0-4a77-9b1b-779a3c8c0c01",
    )
    search_status = composition.run(501)
    assert isinstance(search_status, TransportStatusV2)
    assert search_status.transport_status == "COMPLETED"
    assert search_status.operation == "search_vault"
    search_result = composition._search_capture.last_result
    assert search_result is not None
    candidate = search_result.search.batch.candidates[0]
    search_projection = composition.project_response("search_vault")
    assert search_projection["snapshot_id"] == composition.snapshot.ref.snapshot_id
    assert search_projection["source_revision"] == {
        "kind": "git_commit",
        "commit_sha": source_sha,
    }
    assert any(
        item["node_id"] == candidate.node_id
        and item["content_hash"] == candidate.content_hash
        and item["raw_text"] == candidate.raw_text
        for item in search_projection["items"]
    )

    # This second Issue executes in the same runner and deliberately reuses the
    # exact same PinnedSnapshot, preserving E1's UUID-backed Node ID mapping.
    issues[502] = issue_record(
        502,
        "read_source",
        {
            "node_id": candidate.node_id,
            "expected_hash": candidate.content_hash,
            "scope": "node",
        },
        "7f1511bf-46a5-46cb-a1f7-6b1bb18b3f55",
    )
    read_status = composition.run(502)
    assert isinstance(read_status, TransportStatusV2)
    assert read_status.transport_status == "COMPLETED"
    assert read_status.operation == "read_source"
    read_result = composition._read_capture.last_result
    assert read_result is not None and read_result.status == "ok"
    read_projection = composition.project_response("read_source")
    assert read_projection["snapshot_id"] == search_projection["snapshot_id"]
    assert read_projection["source_revision"] == {
        "kind": "git_commit",
        "commit_sha": source_sha,
    }
    assert read_projection["items"][0]["node_id"] == candidate.node_id
    assert read_projection["items"][0]["content_hash"] == candidate.content_hash
    assert read_projection["items"][0]["raw_text"] == candidate.raw_text

    composition.snapshot.verify_current()
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(composition.snapshot_build.sidecar_root, "status", "--porcelain", "--untracked-files=all") == ""


def test_fresh_ephemeral_reindex_preserves_source_address_node_ids(tmp_path: Path):
    from sfra_search.runtime import search_structural_database

    checkout, source, source_sha = _source_checkout(tmp_path)

    first = build_ephemeral_pinned_snapshot(
        vault_git_root=checkout,
        vault_root=source,
        workspace_root=tmp_path / "runner-one",
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-run-one",
    )
    second = build_ephemeral_pinned_snapshot(
        vault_git_root=checkout,
        vault_root=source,
        workspace_root=tmp_path / "runner-two",
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-run-two",
    )

    def locate(database_path: Path):
        result = search_structural_database(
            database_path,
            "Синтетическая запись для проверки",
            limit=20,
        )
        hits = result["search"]["results"]
        return next(
            hit for hit in hits
            if "Ариана.md" in hit.get("source_path", "")
        )

    first_hit = locate(first.snapshot.database_path)
    second_hit = locate(second.snapshot.database_path)
    assert first.snapshot.ref.vault_commit_sha == second.snapshot.ref.vault_commit_sha == source_sha
    assert first_hit["source_path"] == second_hit["source_path"]
    assert first_hit["node_type"] == second_hit["node_type"]
    assert first_hit["content_hash"] == second_hit["content_hash"]
    assert first_hit["node_id"] == second_hit["node_id"]
    assert first.snapshot.manifest["node_id_strategy"] == "source-address-v1"
    assert second.snapshot.manifest["node_id_strategy"] == "source-address-v1"
    assert first.snapshot.ref.snapshot_id != second.snapshot.ref.snapshot_id

    # The first runner's Node ID + Content Hash is readable from a fresh
    # E1/E3 snapshot in the second runner, without restoring the first SQLite.
    from types import SimpleNamespace

    from sfra_indexer import read_source_scope, resolve_current_node
    from sfra_context_builder import TiktokenCounter
    from sfra_context_integrations import (
        E1SourceReader,
        ReadSourceRequest,
        ReadSourceService,
    )
    from sfra_web_adapter.content_response import project_read_source_result

    source_api = SimpleNamespace(
        read_source_scope=read_source_scope,
        resolve_current_node=resolve_current_node,
    )
    reader = E1SourceReader(source_api, second.snapshot, TiktokenCounter("o200k_base"))
    service = ReadSourceService(reader)
    result = service.read(ReadSourceRequest(
        node_id=first_hit["node_id"],
        expected_hash=first_hit["content_hash"],
        scope="node",
        snapshot=second.snapshot.ref,
    ))
    assert result.status == "ok"
    assert result.snapshot_id == second.snapshot.ref.snapshot_id
    assert result.fragments
    assert result.fragments[0].node_id == first_hit["node_id"]
    assert result.fragments[0].content_hash == first_hit["content_hash"]
    assert result.fragments[0].raw_text
    projection = project_read_source_result(result)
    assert projection["snapshot_id"] == second.snapshot.ref.snapshot_id
    assert projection["source_revision"] == {
        "kind": "git_commit",
        "commit_sha": source_sha,
    }
    assert projection["items"][0]["node_id"] == first_hit["node_id"]
    assert projection["items"][0]["content_hash"] == first_hit["content_hash"]
    assert projection["items"][0]["raw_text"] == result.fragments[0].raw_text
    first.snapshot.verify_current()
    second.snapshot.verify_current()
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""


def _synthetic_issue_record(number: int, operation: str, payload: dict, request_id: str):
    import json

    from sfra_issue_core import IssueRecord

    body = json.dumps(
        {
            "protocol_version": "sfra.issue.v1",
            "request_id": request_id,
            "operation": operation,
            "payload": payload,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    issue = IssueRecord(
        number=number,
        title=f"[SFRA] synthetic {operation}",
        repository_full_name="yeatu/obsidianGP",
        author_login="yeatu",
        body=body,
        is_pull_request=False,
    )
    event = {
        "repository": {"full_name": "yeatu/obsidianGP"},
        "sender": {"login": "yeatu"},
        "issue": {
            "number": number,
            "title": issue.title,
            "body": body,
            "user": {"login": "yeatu"},
        },
    }
    return issue, event


class _SyntheticAuthenticatedCommentPort:
    """In-memory GitHub comment port with the real Actions bot identity."""

    def __init__(self) -> None:
        self.by_issue: dict[int, list[dict[str, object]]] = {}

    def list_comments(self, issue_number: int) -> list[dict[str, object]]:
        return list(self.by_issue.get(issue_number, ()))

    def create_comment(self, issue_number: int, body: str) -> None:
        self.by_issue.setdefault(issue_number, []).append({
            "body": body,
            "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
        })


def _source_projection_from_comment(body: str) -> dict:
    import json

    assert "SFRA source content v1\n" in body
    payload = body.split("SFRA source content v1\n", 1)[1]
    payload = payload.split("```json\n", 1)[1].split("\n```", 1)[0]
    return json.loads(payload)


def test_ephemeral_composition_runs_full_w1_event_worker_and_comment_round_trip(tmp_path: Path):
    import hashlib
    import json

    import pytest

    from sfra_issue_core import TransportStatusV2
    from sfra_web_adapter import handle_opened_event
    from sfra_web_adapter.event import EventRejection
    from sfra_web_adapter.ports import GitHubCommentStatusStore
    from sfra_web_adapter.composition import build_ephemeral_w1_composition

    worker_sha = "e" * 40
    checkout, source, source_sha = _source_checkout(tmp_path)
    comments = _SyntheticAuthenticatedCommentPort()

    search_issue, search_event = _synthetic_issue_record(
        601,
        "search_vault",
        {"query": "Синтетическая запись для проверки", "budget_tokens": 3000},
        "b9d6d108-b1e0-4a77-9b1b-779a3c8c0c01",
    )

    class MutableIssueReader:
        def __init__(self, current):
            self.current = current
            self.calls = []

        def read_issue(self, issue_number):
            self.calls.append(issue_number)
            assert issue_number == self.current.number
            return self.current

    search_reader = MutableIssueReader(search_issue)
    search_composition = build_ephemeral_w1_composition(
        vault_git_root=str(checkout),
        vault_root=str(source),
        workspace_root=str(tmp_path / "runner-search"),
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-w1-search",
        worker_commit_sha=worker_sha,
        issue_reader=search_reader,
        status_store=GitHubCommentStatusStore(comments),
    )

    # An unapproved sender must be rejected before a marker, comment or worker call.
    bad_event = dict(search_event)
    bad_event["sender"] = {"login": "not-the-owner"}
    with pytest.raises(EventRejection, match="sender_not_allowed"):
        handle_opened_event(
            bad_event,
            event_name="issues",
            action="opened",
            comments=comments,
            worker=search_composition.worker,
            snapshot=search_composition.snapshot.ref,
            worker_commit_sha=worker_sha,
            response_projection=search_composition.project_response,
            content_snapshot=search_composition.snapshot,
        )
    assert comments.by_issue == {}
    assert search_reader.calls == []
    assert search_composition._search_capture.last_result is None

    search_outcome = handle_opened_event(
        search_event,
        event_name="issues",
        action="opened",
        comments=comments,
        worker=search_composition.worker,
        snapshot=search_composition.snapshot.ref,
        worker_commit_sha=worker_sha,
        response_projection=search_composition.project_response,
        content_snapshot=search_composition.snapshot,
    )
    assert search_outcome == "COMPLETED", {
        "stored_status": search_composition.worker._status_store.get_status(601).to_mapping(),
        "comments": comments.by_issue.get(601),
    }
    assert search_reader.calls == [601]
    search_comments = comments.by_issue[601]
    assert len(search_comments) == 2
    assert "STARTED" in str(search_comments[0]["body"])
    search_comment = str(search_comments[-1]["body"])
    assert "SFRA transport status v2" in search_comment
    assert '"transport_status":"COMPLETED"' in search_comment
    assert '"request_id":"b9d6d108-b1e0-4a77-9b1b-779a3c8c0c01"' in search_comment
    assert '"worker_commit_sha":"' + worker_sha + '"' in search_comment
    assert len(search_comment.encode("utf-8")) <= 60 * 1024

    search_projection = _source_projection_from_comment(search_comment)
    candidate = search_composition._search_capture.last_result.search.batch.candidates[0]
    assert search_projection["snapshot_id"] == search_composition.snapshot.ref.snapshot_id
    assert search_projection["source_revision"] == {
        "kind": "git_commit",
        "commit_sha": source_sha,
    }
    assert any(
        item["node_id"] == candidate.node_id
        and item["content_hash"] == candidate.content_hash
        and item["raw_text"] == candidate.raw_text
        for item in search_projection["items"]
    )
    assert "deferred" not in json.dumps(search_projection["items"], ensure_ascii=False)
    search_composition.snapshot.verify_current()

    # A later runner rebuilds the E1 index from the same exact source commit.
    # source-address-v1 preserves the logical Node ID while the physical
    # PinnedSnapshot and local sidecar identities are new.
    read_issue, read_event = _synthetic_issue_record(
        602,
        "read_source",
        {
            "node_id": candidate.node_id,
            "expected_hash": candidate.content_hash,
            "scope": "node",
        },
        "7f1511bf-46a5-46cb-a1f7-6b1bb18b3f55",
    )
    read_reader = MutableIssueReader(read_issue)
    read_composition = build_ephemeral_w1_composition(
        vault_git_root=str(checkout),
        vault_root=str(source),
        workspace_root=str(tmp_path / "runner-read"),
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-w1-read",
        worker_commit_sha=worker_sha,
        issue_reader=read_reader,
        status_store=GitHubCommentStatusStore(comments),
    )
    assert read_composition.snapshot.ref.vault_commit_sha == source_sha
    assert read_composition.snapshot.ref.snapshot_id != search_composition.snapshot.ref.snapshot_id

    read_outcome = handle_opened_event(
        read_event,
        event_name="issues",
        action="opened",
        comments=comments,
        worker=read_composition.worker,
        snapshot=read_composition.snapshot.ref,
        worker_commit_sha=worker_sha,
        response_projection=read_composition.project_response,
        content_snapshot=read_composition.snapshot,
    )
    stored_read_status = read_composition.worker._status_store.get_status(602)
    assert read_outcome == "COMPLETED", {
        "transport_status": stored_read_status.transport_status,
        "error_code": stored_read_status.error_code,
    }
    assert read_reader.calls == [602]
    read_comments = comments.by_issue[602]
    assert len(read_comments) == 2
    read_comment = str(read_comments[-1]["body"])
    assert "SFRA transport status v2" in read_comment
    assert '"transport_status":"COMPLETED"' in read_comment
    read_projection = _source_projection_from_comment(read_comment)
    assert read_projection["snapshot_id"] == read_composition.snapshot.ref.snapshot_id
    assert read_projection["snapshot_id"] != search_projection["snapshot_id"]
    assert read_projection["source_revision"] == {
        "kind": "git_commit",
        "commit_sha": source_sha,
    }
    assert read_projection["items"][0]["node_id"] == candidate.node_id
    assert read_projection["items"][0]["content_hash"] == candidate.content_hash
    assert read_projection["items"][0]["raw_text"] == candidate.raw_text
    assert len(read_comment.encode("utf-8")) <= 60 * 1024

    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(search_composition.snapshot_build.sidecar_root, "status", "--porcelain", "--untracked-files=all") == ""
    search_composition.snapshot.verify_current()
    read_composition.snapshot.verify_current()
    assert _git(read_composition.snapshot_build.sidecar_root, "status", "--porcelain", "--untracked-files=all") == ""


def test_w1_handler_rejects_changed_issue_body_before_ephemeral_worker_services(tmp_path: Path):
    import json

    from sfra_issue_core import TransportStatusV2
    from sfra_web_adapter import handle_opened_event
    from sfra_web_adapter.ports import GitHubCommentStatusStore
    from sfra_web_adapter.composition import build_ephemeral_w1_composition

    worker_sha = "e" * 40
    checkout, source, source_sha = _source_checkout(tmp_path)
    original, event = _synthetic_issue_record(
        603,
        "search_vault",
        {"query": "Синтетическая запись", "budget_tokens": 3000},
        "9b1d2713-53f0-4b42-8a61-2e60b6c9b05a",
    )
    changed, _ = _synthetic_issue_record(
        603,
        "search_vault",
        {"query": "изменённый текст запроса", "budget_tokens": 3000},
        "9b1d2713-53f0-4b42-8a61-2e60b6c9b05a",
    )

    class ChangedIssueReader:
        def read_issue(self, issue_number):
            assert issue_number == 603
            return changed

    comments = _SyntheticAuthenticatedCommentPort()
    composition = build_ephemeral_w1_composition(
        vault_git_root=str(checkout),
        vault_root=str(source),
        workspace_root=str(tmp_path / "runner-changed"),
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-w1-changed-body",
        worker_commit_sha=worker_sha,
        issue_reader=ChangedIssueReader(),
        status_store=GitHubCommentStatusStore(comments),
    )
    outcome = handle_opened_event(
        event,
        event_name="issues",
        action="opened",
        comments=comments,
        worker=composition.worker,
        snapshot=composition.snapshot.ref,
        worker_commit_sha=worker_sha,
        response_projection=composition.project_response,
        content_snapshot=composition.snapshot,
    )
    assert outcome == "REJECTED"
    assert composition._search_capture.last_result is None
    assert composition._read_capture.last_result is None
    assert len(comments.by_issue[603]) == 2
    rendered = str(comments.by_issue[603][-1]["body"])
    assert '"transport_status":"REJECTED"' in rendered
    assert "request_body_changed" in rendered
    assert "Синтетическая запись" not in rendered
    assert "изменённый текст запроса" not in rendered
    composition.snapshot.verify_current()



def test_w1_search_result_can_be_read_from_a_fresh_runner_snapshot(tmp_path: Path):
    from sfra_web_adapter import handle_opened_event
    from sfra_web_adapter.ports import GitHubCommentStatusStore
    from sfra_web_adapter.composition import build_ephemeral_w1_composition

    worker_sha = "f" * 40
    checkout, source, source_sha = _source_checkout(tmp_path)
    comments = _SyntheticAuthenticatedCommentPort()

    search_issue, search_event = _synthetic_issue_record(
        801,
        "search_vault",
        {"query": "Синтетическая запись для проверки", "budget_tokens": 3000},
        "40d4a4b5-7d8a-41a9-a6d4-9d08d09a3801",
    )

    class FixedIssueReader:
        def __init__(self, issue):
            self.issue = issue
            self.calls = []

        def read_issue(self, issue_number):
            self.calls.append(issue_number)
            assert issue_number == self.issue.number
            return self.issue

    search_reader = FixedIssueReader(search_issue)
    search_composition = build_ephemeral_w1_composition(
        vault_git_root=str(checkout),
        vault_root=str(source),
        workspace_root=str(tmp_path / "runner-a"),
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-cross-run-search",
        worker_commit_sha=worker_sha,
        issue_reader=search_reader,
        status_store=GitHubCommentStatusStore(comments),
    )
    search_outcome = handle_opened_event(
        search_event,
        event_name="issues",
        action="opened",
        comments=comments,
        worker=search_composition.worker,
        snapshot=search_composition.snapshot.ref,
        worker_commit_sha=worker_sha,
        response_projection=search_composition.project_response,
        content_snapshot=search_composition.snapshot,
    )
    assert search_outcome == "COMPLETED"
    assert search_reader.calls == [801]
    search_comment = str(comments.by_issue[801][-1]["body"])
    search_projection = _source_projection_from_comment(search_comment)
    candidate = search_composition._search_capture.last_result.search.batch.candidates[0]
    assert any(
        item["node_id"] == candidate.node_id
        and item["content_hash"] == candidate.content_hash
        and item["raw_text"] == candidate.raw_text
        for item in search_projection["items"]
    )

    read_issue, read_event = _synthetic_issue_record(
        802,
        "read_source",
        {"node_id": candidate.node_id, "expected_hash": candidate.content_hash, "scope": "node"},
        "d7cbd31d-cd15-4a38-8c68-9be3b3188a3e",
    )
    read_reader = FixedIssueReader(read_issue)
    read_composition = build_ephemeral_w1_composition(
        vault_git_root=str(checkout),
        vault_root=str(source),
        workspace_root=str(tmp_path / "runner-b"),
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-cross-run-read",
        worker_commit_sha=worker_sha,
        issue_reader=read_reader,
        status_store=GitHubCommentStatusStore(comments),
    )
    assert read_composition.snapshot.ref.vault_commit_sha == source_sha
    assert read_composition.snapshot.ref.snapshot_id != search_composition.snapshot.ref.snapshot_id
    assert read_composition.snapshot.manifest["node_id_strategy"] == "source-address-v1"
    assert read_composition.snapshot.manifest["node_id_source_identity"] == "github:yeatu/obsidianGP@main:ГП"

    read_outcome = handle_opened_event(
        read_event,
        event_name="issues",
        action="opened",
        comments=comments,
        worker=read_composition.worker,
        snapshot=read_composition.snapshot.ref,
        worker_commit_sha=worker_sha,
        response_projection=read_composition.project_response,
        content_snapshot=read_composition.snapshot,
    )
    assert read_outcome == "COMPLETED"
    assert read_reader.calls == [802]
    read_result = read_composition._read_capture.last_result
    assert read_result is not None and read_result.status == "ok"
    read_projection = _source_projection_from_comment(str(comments.by_issue[802][-1]["body"]))
    assert read_projection["snapshot_id"] == read_composition.snapshot.ref.snapshot_id
    assert read_projection["snapshot_id"] != search_projection["snapshot_id"]
    assert read_projection["source_revision"] == {"kind": "git_commit", "commit_sha": source_sha}
    assert read_projection["items"][0]["node_id"] == candidate.node_id
    assert read_projection["items"][0]["content_hash"] == candidate.content_hash
    assert read_projection["items"][0]["raw_text"] == candidate.raw_text
    search_composition.snapshot.verify_current()
    read_composition.snapshot.verify_current()
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(search_composition.snapshot_build.sidecar_root, "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(read_composition.snapshot_build.sidecar_root, "status", "--porcelain", "--untracked-files=all") == ""


class _FakeGitHubRESTClient:
    """In-memory GitHub REST shape for the production adapter ports."""

    def __init__(self):
        self.issues = {}
        self.by_issue = {}
        self.issue_reads = []
        self.comment_reads = []
        self.comment_writes = []

    def set_issue(self, issue):
        self.issues[issue["number"]] = issue

    def get_issue(self, issue_number):
        self.issue_reads.append(issue_number)
        return dict(self.issues[issue_number])

    def list_comments(self, issue_number):
        self.comment_reads.append(issue_number)
        return list(self.by_issue.get(issue_number, ()))

    def create_comment(self, issue_number, body):
        record = {
            "body": body,
            "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
        }
        self.by_issue.setdefault(issue_number, []).append(record)
        self.comment_writes.append((issue_number, body))


def _fake_rest_issue(issue):
    return {
        "number": issue.number,
        "title": issue.title,
        "body": issue.body,
        "user": {"login": issue.author_login},
    }


def test_github_rest_ports_compose_real_sfra_search_and_cross_runner_read(tmp_path: Path):
    import hashlib

    from sfra_web_adapter import handle_github_issue_opened_event

    worker_sha = "a" * 40
    checkout, source, source_sha = _source_checkout(tmp_path)
    client = _FakeGitHubRESTClient()

    search_issue, search_event = _synthetic_issue_record(
        901,
        "search_vault",
        {"query": "Синтетическая запись для проверки", "budget_tokens": 3000},
        "a9d6d108-b1e0-4a77-9b1b-779a3c8c0c01",
    )
    client.set_issue(_fake_rest_issue(search_issue))
    search_execution = handle_github_issue_opened_event(
        client=client,
        payload=search_event,
        event_name="issues",
        action="opened",
        vault_git_root=str(checkout),
        vault_root=str(source),
        workspace_root=str(tmp_path / "github-runner-search"),
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-github-search",
        worker_commit_sha=worker_sha,
    )

    assert search_execution.outcome == "COMPLETED"
    assert search_execution.source_commit_sha == source_sha
    assert client.issue_reads == [901, 901, 901]
    assert len(client.by_issue[901]) == 2
    search_comments = client.by_issue[901]
    search_body_digest = hashlib.sha256(search_issue.body.encode("utf-8")).hexdigest()
    assert f"body_sha256={search_body_digest} state=STARTED" in str(search_comments[0]["body"])
    assert client.comment_reads.count(901) >= 2
    search_comment = str(search_comments[-1]["body"])
    assert "SFRA transport status v2" in search_comment
    assert '"transport_status":"COMPLETED"' in search_comment
    assert '"request_id":"a9d6d108-b1e0-4a77-9b1b-779a3c8c0c01"' in search_comment
    assert f'"worker_commit_sha":"{worker_sha}"' in search_comment
    search_projection = _source_projection_from_comment(search_comment)
    assert search_projection["snapshot_id"] == search_execution.snapshot_id
    assert search_projection["source_revision"] == {
        "kind": "git_commit",
        "commit_sha": source_sha,
    }
    assert search_projection["items"]
    candidate = search_projection["items"][0]
    assert candidate["node_id"].startswith("node_")
    assert candidate["content_hash"].startswith("sha256:")
    assert candidate["raw_text"] == "# Ариана\n\n> [!note] Состояние\n> Синтетическая запись для проверки.\n"

    # A second independent runner reads the exact logical address returned by A.
    read_issue, read_event = _synthetic_issue_record(
        902,
        "read_source",
        {
            "node_id": candidate["node_id"],
            "expected_hash": candidate["content_hash"],
            "scope": "node",
        },
        "b7cbd31d-cd15-4a38-8c68-9be3b3188a3e",
    )
    client.set_issue(_fake_rest_issue(read_issue))
    read_execution = handle_github_issue_opened_event(
        client=client,
        payload=read_event,
        event_name="issues",
        action="opened",
        vault_git_root=str(checkout),
        vault_root=str(source),
        workspace_root=str(tmp_path / "github-runner-read"),
        source_commit_sha=source_sha,
        workflow_run_id="synthetic-github-read",
        worker_commit_sha=worker_sha,
    )

    assert read_execution.outcome == "COMPLETED"
    assert read_execution.source_commit_sha == source_sha
    assert read_execution.snapshot_id != search_execution.snapshot_id
    assert client.issue_reads == [901, 901, 901, 902, 902, 902]
    assert len(client.by_issue[902]) == 2
    read_comments = client.by_issue[902]
    read_body_digest = hashlib.sha256(read_issue.body.encode("utf-8")).hexdigest()
    assert f"body_sha256={read_body_digest} state=STARTED" in str(read_comments[0]["body"])
    assert client.comment_reads.count(902) >= 2
    read_comment = str(read_comments[-1]["body"])
    assert "SFRA transport status v2" in read_comment
    assert '"transport_status":"COMPLETED"' in read_comment
    assert '"request_id":"b7cbd31d-cd15-4a38-8c68-9be3b3188a3e"' in read_comment
    assert f'"worker_commit_sha":"{worker_sha}"' in read_comment
    read_projection = _source_projection_from_comment(read_comment)
    assert read_projection["snapshot_id"] == read_execution.snapshot_id
    assert read_projection["snapshot_id"] != search_projection["snapshot_id"]
    assert read_projection["source_revision"] == search_projection["source_revision"]
    assert read_projection["items"][0]["node_id"] == candidate["node_id"]
    assert read_projection["items"][0]["content_hash"] == candidate["content_hash"]
    assert read_projection["items"][0]["raw_text"] == candidate["raw_text"]
    assert len(read_comment.encode("utf-8")) <= 60 * 1024

    assert len(client.comment_writes) == 4
    assert all(len(body.encode("utf-8")) <= 60 * 1024 for _, body in client.comment_writes)
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(tmp_path / "github-runner-search" / "sidecar", "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(tmp_path / "github-runner-read" / "sidecar", "status", "--porcelain", "--untracked-files=all") == ""


def test_github_rest_composition_rejects_unauthorised_event_before_indexing(tmp_path: Path):
    from sfra_web_adapter import EventRejection, handle_github_issue_opened_event

    worker_sha = "b" * 40
    checkout, source, source_sha = _source_checkout(tmp_path)
    issue, event = _synthetic_issue_record(
        903,
        "search_vault",
        {"query": "Синтетическая запись для проверки", "budget_tokens": 3000},
        "c9d6d108-b1e0-4a77-9b1b-779a3c8c0c01",
    )
    event["sender"] = {"login": "not-the-owner"}
    client = _FakeGitHubRESTClient()
    client.set_issue(_fake_rest_issue(issue))
    workspace = tmp_path / "unauthorised-runner"

    with pytest.raises(EventRejection, match="sender_not_allowed"):
        handle_github_issue_opened_event(
            client=client,
            payload=event,
            event_name="issues",
            action="opened",
            vault_git_root=str(checkout),
            vault_root=str(source),
            workspace_root=str(workspace),
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-github-unauthorised",
            worker_commit_sha=worker_sha,
        )

    assert client.issue_reads == []
    assert client.comment_reads == []
    assert client.comment_writes == []
    assert not workspace.exists()
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""


def _disabled_worker_environment(checkout: Path, runner_temp: Path, event_path: Path, source_sha: str):
    return {
        "SFRA_GITHUB_WORKER_ENABLED": "1",
        "GITHUB_REPOSITORY": "yeatu/obsidianGP",
        "GITHUB_EVENT_NAME": "issues",
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_SHA": source_sha,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKSPACE": str(checkout),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_RUN_ID": "30001",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_TOKEN": "synthetic-token-never-sent-to-network",
    }


def test_w1_actions_entrypoint_disabled_before_event_or_client_access():
    from sfra_web_adapter.entrypoint import WorkerEntrypointDisabled, run_enabled_worker

    calls = []

    def event_reader(path):
        calls.append(("event", path))
        raise AssertionError("disabled entrypoint must not read the event file")

    def client_factory(token, repository):
        calls.append(("client", repository))
        raise AssertionError("disabled entrypoint must not construct a GitHub client")

    with pytest.raises(WorkerEntrypointDisabled):
        run_enabled_worker(
            {"SFRA_GITHUB_WORKER_ENABLED": "0"},
            event_reader=event_reader,
            client_factory=client_factory,
        )
    assert calls == []


def test_w1_actions_entrypoint_rejects_unauthorised_event_before_client_or_index(tmp_path: Path):
    import json

    from sfra_web_adapter.event import EventRejection
    from sfra_web_adapter.entrypoint import run_enabled_worker

    checkout, source, source_sha = _source_checkout(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    issue, event = _synthetic_issue_record(
        911,
        "search_vault",
        {"query": "Синтетическая запись для проверки", "budget_tokens": 3000},
        "c11a4a5d-8365-45e4-b8eb-0d2b379fb911",
    )
    event["action"] = "opened"
    event["sender"] = {"login": "not-the-owner"}
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
    env = _disabled_worker_environment(checkout, runner_temp, event_path, source_sha)
    client_calls = []

    with pytest.raises(EventRejection, match="sender_not_allowed"):
        run_enabled_worker(
            env,
            client_factory=lambda token, repository: client_calls.append((token, repository)),
        )

    assert client_calls == []
    assert list(runner_temp.iterdir()) == []
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""


def test_w1_actions_entrypoint_runs_exact_sha_with_fake_rest_and_cleans_temp_workspace(tmp_path: Path):
    import json
    import hashlib

    from sfra_web_adapter.entrypoint import run_enabled_worker

    checkout, source, source_sha = _source_checkout(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    issue, event = _synthetic_issue_record(
        912,
        "search_vault",
        {"query": "Синтетическая запись для проверки", "budget_tokens": 3000},
        "d2111c4f-e5b1-4672-b2bd-5ba2e1b8912a",
    )
    event["action"] = "opened"
    client = _FakeGitHubRESTClient()
    client.set_issue(_fake_rest_issue(issue))
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
    env = _disabled_worker_environment(checkout, runner_temp, event_path, source_sha)
    factory_calls = []

    def client_factory(token, repository):
        factory_calls.append((token, repository))
        return client

    execution = run_enabled_worker(env, client_factory=client_factory)
    workspace = runner_temp / "sfra-w1-30001-attempt-1"

    assert execution.outcome == "COMPLETED"
    assert execution.source_commit_sha == source_sha
    assert execution.snapshot_id
    assert factory_calls == [("synthetic-token-never-sent-to-network", "yeatu/obsidianGP")]
    assert client.issue_reads == [912, 912, 912]
    assert len(client.by_issue[912]) == 2
    started = str(client.by_issue[912][0]["body"])
    final = str(client.by_issue[912][-1]["body"])
    assert f"body_sha256={hashlib.sha256(issue.body.encode('utf-8')).hexdigest()} state=STARTED" in started
    assert '"request_id":"d2111c4f-e5b1-4672-b2bd-5ba2e1b8912a"' in final
    assert f'"worker_commit_sha":"{source_sha}"' in final
    assert len(final.encode("utf-8")) <= 60 * 1024
    assert not workspace.exists()
    assert list(runner_temp.iterdir()) == []
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""


def test_w1_actions_entrypoint_rejects_non_main_ref_before_reading_event(tmp_path: Path):
    from sfra_web_adapter.entrypoint import WorkerEntrypointConfigurationError, run_enabled_worker

    checkout, source, source_sha = _source_checkout(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    env = _disabled_worker_environment(checkout, runner_temp, tmp_path / "missing-event.json", source_sha)
    env["GITHUB_REF"] = "refs/heads/feature"
    calls = []

    with pytest.raises(WorkerEntrypointConfigurationError, match="main branch event context"):
        run_enabled_worker(
            env,
            event_reader=lambda path: calls.append(("event", path)),
            client_factory=lambda token, repository: calls.append(("client", repository)),
        )

    assert calls == []
    assert list(runner_temp.iterdir()) == []
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""


def test_w1_actions_entrypoint_event_file_size_is_bounded(tmp_path: Path):
    from sfra_web_adapter.entrypoint import WorkerEntrypointConfigurationError, _read_event_file

    event_path = tmp_path / "oversized-event.json"
    event_path.write_bytes(b" " * (256 * 1024 + 1))
    with pytest.raises(WorkerEntrypointConfigurationError, match="256 KiB limit"):
        _read_event_file(str(event_path))


def test_w1_actions_entrypoint_rejects_non_opened_payload_action_before_client(tmp_path: Path):
    import json

    from sfra_web_adapter.event import EventRejection
    from sfra_web_adapter.entrypoint import run_enabled_worker

    checkout, _, source_sha = _source_checkout(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    issue, event = _synthetic_issue_record(
        916,
        "search_vault",
        {"query": "Синтетическая запись для проверки", "budget_tokens": 3000},
        "e18d7b39-d7ac-48ef-8a40-c5df9616b916",
    )
    event["action"] = "edited"
    event_path = tmp_path / "edited-event.json"
    event_path.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
    env = _disabled_worker_environment(checkout, runner_temp, event_path, source_sha)
    calls = []

    with pytest.raises(EventRejection, match="unsupported_event"):
        run_enabled_worker(
            env,
            client_factory=lambda token, repository: calls.append((token, repository)),
        )

    assert calls == []
    assert list(runner_temp.iterdir()) == []
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""


def test_w1_actions_entrypoint_rejects_environment_action_mismatch(tmp_path: Path):
    import json

    from sfra_web_adapter.entrypoint import WorkerEntrypointConfigurationError, run_enabled_worker

    checkout, _, source_sha = _source_checkout(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    issue, event = _synthetic_issue_record(
        917,
        "search_vault",
        {"query": "Синтетическая запись для проверки", "budget_tokens": 3000},
        "e28d7b39-d7ac-48ef-8a40-c5df9616b917",
    )
    event["action"] = "opened"
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
    env = _disabled_worker_environment(checkout, runner_temp, event_path, source_sha)
    env["GITHUB_EVENT_ACTION"] = "edited"
    calls = []

    with pytest.raises(WorkerEntrypointConfigurationError, match="differs from the webhook payload action"):
        run_enabled_worker(
            env,
            client_factory=lambda token, repository: calls.append((token, repository)),
        )

    assert calls == []
    assert list(runner_temp.iterdir()) == []
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""


@pytest.mark.parametrize("failure_stage", ["build", "worker"])
def test_w1_actions_entrypoint_cleans_partial_workspace_after_failure(
    tmp_path: Path, monkeypatch, failure_stage: str
):
    import json

    from sfra_web_adapter.entrypoint import run_enabled_worker
    import sfra_web_adapter.github_worker as github_worker

    checkout, source, source_sha = _source_checkout(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    issue, event = _synthetic_issue_record(
        913,
        "search_vault",
        {"query": "Синтетическая проверка очистки", "budget_tokens": 3000},
        "e3111c4f-e5b1-4672-b2bd-5ba2e1b8912a",
    )
    event["action"] = "opened"
    client = _FakeGitHubRESTClient()
    client.set_issue(_fake_rest_issue(issue))
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
    env = _disabled_worker_environment(checkout, runner_temp, event_path, source_sha)

    class _Snapshot:
        ref = type(
            "SnapshotRef",
            (),
            {"snapshot_id": "sha256:" + "c" * 64, "vault_commit_sha": source_sha},
        )()

        def verify_current(self):
            return None

    class _FailingWorker:
        def run(self, issue_number, *, snapshot, worker_commit_sha):
            raise RuntimeError("synthetic worker failure")

    def partial_build(**kwargs):
        workspace = Path(kwargs["workspace_root"])
        workspace.mkdir(parents=True)
        (workspace / "partial-index.sqlite").write_bytes(b"synthetic partial index")
        if failure_stage == "build":
            raise RuntimeError("synthetic snapshot build failure")
        return type(
            "SyntheticComposition",
            (),
            {
                "snapshot": _Snapshot(),
                "worker": _FailingWorker(),
                "project_response": staticmethod(lambda operation: None),
            },
        )()

    monkeypatch.setattr(
        github_worker, "build_ephemeral_w1_composition", partial_build
    )

    expected_message = (
        "synthetic snapshot build failure"
        if failure_stage == "build"
        else "synthetic worker failure"
    )
    with pytest.raises(RuntimeError, match=expected_message):
        run_enabled_worker(
            env,
            client_factory=lambda token, repository: client,
        )

    workspace = runner_temp / "sfra-w1-30001-attempt-1"
    assert not workspace.exists()
    assert list(runner_temp.iterdir()) == []
    assert client.issue_reads == ([913, 913] if failure_stage == "worker" else [913])
    assert len(client.by_issue[913]) == 1
    assert "state=STARTED" in str(client.by_issue[913][0]["body"])
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""


def test_e1_index_failure_exposes_only_a_safe_stage_code(tmp_path: Path, monkeypatch):
    import sfra_indexer

    checkout, source, source_sha = _source_checkout(tmp_path)

    def fail_index(*args, **kwargs):
        raise RuntimeError("private source fragment and local path")

    monkeypatch.setattr(sfra_indexer, "index_vault", fail_index)

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-stage-diagnostic",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_E1_INDEX_ERROR"
    assert "private source fragment" not in str(captured.value)
    assert str(tmp_path) not in str(captured.value)



def test_dependency_import_failure_has_a_safe_stage_code(tmp_path: Path, monkeypatch):
    import builtins

    checkout, source, source_sha = _source_checkout(tmp_path)
    original_import = builtins.__import__

    def fail_e1_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "sfra_indexer":
            raise ImportError("private package path and environment detail")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fail_e1_import)

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-dependency-failure",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_DEPENDENCY_ERROR"
    assert "private package path" not in str(captured.value)
    assert "environment detail" not in str(captured.value)


def test_sidecar_creation_failure_has_a_safe_stage_code(tmp_path: Path, monkeypatch):
    from sfra_indexer import state as index_state

    checkout, source, source_sha = _source_checkout(tmp_path)

    def fail_sidecar(*args, **kwargs):
        raise RuntimeError("private source path and SQLite detail")

    monkeypatch.setattr(index_state, "create_state_snapshot", fail_sidecar)

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-sidecar-failure",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SIDECAR_BUILD_ERROR"
    assert "private source path" not in str(captured.value)
    assert "SQLite detail" not in str(captured.value)


def test_e3_binding_failure_has_a_safe_stage_code(tmp_path: Path, monkeypatch):
    import sfra_context_integrations

    checkout, source, source_sha = _source_checkout(tmp_path)

    def fail_binding(*args, **kwargs):
        raise RuntimeError("private manifest path and identity detail")

    monkeypatch.setattr(sfra_context_integrations, "bind_pinned_snapshot", fail_binding)

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-e3-failure",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_E3_BIND_ERROR"
    assert "private manifest path" not in str(captured.value)
    assert "identity detail" not in str(captured.value)


def test_final_integrity_failure_has_a_safe_stage_code(tmp_path: Path, monkeypatch):
    import sfra_web_adapter.ephemeral_snapshot as snapshot_module

    checkout, source, source_sha = _source_checkout(tmp_path)
    original_git = snapshot_module._git
    checkout_status_checks = 0

    def fail_final_checkout_check(root: Path, *arguments: str) -> str:
        nonlocal checkout_status_checks
        if (
            Path(root).resolve() == checkout.resolve()
            and arguments == (
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--",
                "ГП",
            )
        ):
            checkout_status_checks += 1
            if checkout_status_checks == 5:
                raise RuntimeError("private final integrity details")
        return original_git(root, *arguments)

    monkeypatch.setattr(snapshot_module, "_git", fail_final_checkout_check)

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-final-verification-failure",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_FINAL_VERIFY_ERROR"
    assert "private final integrity details" not in str(captured.value)



def test_rejects_non_allowlisted_source_origin_with_safe_code(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)
    _git(checkout, "remote", "set-url", "origin", "https://github.com/example/not-the-source")

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-origin-failure",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_ORIGIN_ERROR"
    assert "example/not-the-source" not in str(captured.value)


def test_rejects_wrong_source_subtree_with_safe_code(tmp_path: Path):
    checkout, _, source_sha = _source_checkout(tmp_path)
    other = tmp_path / "other"
    other.mkdir()

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=other,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-source-path-failure",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_PATH_ERROR"


def test_source_root_symlink_has_a_safe_code(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)
    source_link = tmp_path / "ГП-link"
    source_link.symlink_to(source, target_is_directory=True)

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source_link,
            workspace_root=tmp_path / "runner-temp",
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-source-root-symlink",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_ROOT_ERROR"


def test_source_root_parent_traversal_is_rejected_before_resolution(
    tmp_path: Path,
) -> None:
    checkout, source, source_sha = _source_checkout(tmp_path)
    traversal_source = checkout / "nested" / ".." / "ГП"
    workspace = tmp_path / "runner-source-parent-traversal"

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=traversal_source,
            workspace_root=workspace,
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-source-parent-traversal",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_ROOT_ERROR"
    assert not workspace.exists()


def test_source_checkout_parent_traversal_is_rejected_before_resolution(
    tmp_path: Path,
) -> None:
    checkout, source, source_sha = _source_checkout(tmp_path)
    traversal_checkout = tmp_path / "nested" / ".." / "repo"
    workspace = tmp_path / "runner-checkout-parent-traversal"

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=traversal_checkout,
            vault_root=source,
            workspace_root=workspace,
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-checkout-parent-traversal",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_CHECKOUT_PATH_ERROR"
    assert not workspace.exists()


def test_source_root_symlink_parent_is_rejected_before_resolution(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)
    linked_parent = tmp_path / "linked-checkout"
    linked_parent.symlink_to(checkout, target_is_directory=True)
    source_through_link = linked_parent / "ГП"
    workspace = tmp_path / "runner-symlink-parent"

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=checkout,
            vault_root=source_through_link,
            workspace_root=workspace,
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-source-parent-symlink",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_ROOT_ERROR"
    assert not workspace.exists()


def test_source_checkout_symlink_parent_is_rejected_before_resolution(tmp_path: Path):
    checkout, source, source_sha = _source_checkout(tmp_path)
    linked_parent = tmp_path / "linked-checkout-parent"
    linked_parent.symlink_to(tmp_path, target_is_directory=True)
    linked_checkout = linked_parent / "repo"
    workspace = tmp_path / "runner-checkout-symlink-parent"

    with pytest.raises(EphemeralSnapshotError) as captured:
        build_ephemeral_pinned_snapshot(
            vault_git_root=linked_checkout,
            vault_root=source,
            workspace_root=workspace,
            source_commit_sha=source_sha,
            workflow_run_id="synthetic-checkout-parent-symlink",
        )

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_CHECKOUT_PATH_ERROR"
    assert not workspace.exists()


def test_source_special_file_has_a_safe_code(tmp_path: Path):
    import os
    from sfra_web_adapter.ephemeral_snapshot import _validate_source_tree

    source = tmp_path / "synthetic-source"
    source.mkdir()
    os.mkfifo(source / "synthetic.fifo")

    with pytest.raises(EphemeralSnapshotError) as captured:
        _validate_source_tree(source)

    assert captured.value.diagnostic_code == "EPHEMERAL_SOURCE_SPECIAL_FILE_ERROR"
