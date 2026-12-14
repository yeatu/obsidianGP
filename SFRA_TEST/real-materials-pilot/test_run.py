from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import runpy


_RUNNER = Path(__file__).with_name("run.py")
_RUNNER_NAMESPACE = runpy.run_path(str(_RUNNER))
extract_json_section = _RUNNER_NAMESPACE["extract_json_section"]
validate_full_commit_sha = _RUNNER_NAMESPACE["validate_full_commit_sha"]
PilotFailure = _RUNNER_NAMESPACE["PilotFailure"]
list_markdown_files = _RUNNER_NAMESPACE["list_markdown_files"]
resolve_path_without_symlinks = _RUNNER_NAMESPACE["resolve_path_without_symlinks"]


def test_pilot_rejects_markdown_outside_the_pinned_git_inventory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_root = tmp_path / "ГП"
    source_root.mkdir()
    tracked = source_root / "tracked.md"
    ignored = source_root / "ignored.md"
    tracked.write_text("# tracked" + chr(10), encoding="utf-8")
    ignored.write_text("# ignored" + chr(10), encoding="utf-8")
    pinned_sha = "a" * 40
    validator = _RUNNER_NAMESPACE["validate_pinned_markdown_inventory"]
    monkeypatch.setitem(validator.__globals__, "git", lambda *_args: pinned_sha)

    with pytest.raises(PilotFailure, match="differs from the pinned source Git tree"):
        _RUNNER_NAMESPACE["validate_pinned_markdown_inventory"](
            tmp_path,
            source_root,
            [tracked, ignored],
            {"tracked.md"},
            pinned_sha,
        )



def test_list_markdown_files_rejects_nested_file_symlink(tmp_path: Path) -> None:
    source_root = tmp_path / "ГП"
    source_root.mkdir()
    outside_file = tmp_path / "outside.md"
    outside_file.write_text("must not be read", encoding="utf-8")
    (source_root / "linked.md").symlink_to(outside_file)

    with pytest.raises(PilotFailure, match="symbolic link"):
        list_markdown_files(source_root)


def test_list_markdown_files_rejects_nested_directory_symlink(tmp_path: Path) -> None:
    source_root = tmp_path / "ГП"
    source_root.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "outside.md").write_text("must not be read", encoding="utf-8")
    (source_root / "linked-dir").symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(PilotFailure, match="symbolic link"):
        list_markdown_files(source_root)


def test_list_markdown_files_preflights_document_size_before_content_read(
    monkeypatch,
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "ГП"
    source_root.mkdir()
    (source_root / "oversized.md").write_bytes(b"x" * 9)
    monkeypatch.setitem(list_markdown_files.__globals__, "_MAX_MARKDOWN_DOCUMENT_BYTES", 8)

    with pytest.raises(PilotFailure, match="configured byte limit"):
        list_markdown_files(source_root)


def test_list_markdown_files_stops_directory_scan_at_entry_budget(
    monkeypatch,
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "ГП"
    source_root.mkdir()
    consumed: list[int] = []

    class FakeEntry:
        def __init__(self, index: int) -> None:
            self.name = f"entry-{index}"
            self.path = str(source_root / self.name)

        def is_symlink(self) -> bool:
            return False

    class FakeScan:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            for index in range(10):
                consumed.append(index)
                yield FakeEntry(index)

    monkeypatch.setitem(list_markdown_files.__globals__, "_MAX_SOURCE_TREE_ENTRIES", 2)
    monkeypatch.setattr(_RUNNER_NAMESPACE["os"], "scandir", lambda _path: FakeScan())

    with pytest.raises(PilotFailure, match="configured entry limit"):
        list_markdown_files(source_root)

    assert consumed == [0, 1, 2]


def test_validate_full_commit_sha_accepts_only_full_lowercase_sha() -> None:
    valid = "0123456789abcdef0123456789abcdef01234567"
    assert validate_full_commit_sha(valid, "source SHA") == valid


def test_validate_full_commit_sha_rejects_non_commit_refs_and_malformed_values() -> None:
    invalid_values = (
        "",
        None,
        "main",
        "refs/heads/main",
        "0123456789abcdef0123456789abcdef0123456",
        "0123456789abcdef0123456789abcdef012345678",
        "A" * 40,
        "g" * 40,
    )
    for value in invalid_values:
        try:
            validate_full_commit_sha(value, "source SHA")
        except PilotFailure:
            continue
        raise AssertionError(f"non-commit value accepted: {value!r}")


def test_extract_json_section_uses_fence_newline_not_escaped_json_newline() -> None:
    payload = {
        "content_status": "included",
        "items": [{"raw_text": "first line\nsecond line"}],
    }
    comment = (
        "SFRA source content v1\n"
        "```json\n"
        + json.dumps(payload, ensure_ascii=False)
        + "\n```\n"
    )

    parsed = extract_json_section(comment, "SFRA source content v1")

    assert parsed == payload
    assert parsed["items"][0]["raw_text"] == "first line\nsecond line"


def test_extract_json_section_handles_crlf_comment_lines() -> None:
    payload = {"content_status": "included", "items": [{"node_id": "node_example"}]}
    comment = (
        "SFRA source content v1\r\n"
        "```json\r\n"
        + json.dumps(payload)
        + "\r\n```\r\n"
    )

    parsed = extract_json_section(comment, "SFRA source content v1")

    assert parsed == payload


def test_pilot_workflow_sparse_checkouts_keep_source_out_of_harness_checkout() -> None:
    repository_root = Path(__file__).resolve().parents[2]
    workflow = (
        repository_root / ".github" / "workflows" / "sfra-w1-real-materials-pilot.yml"
    ).read_text(encoding="utf-8")

    code_step_start = workflow.index(
        "- name: Check out only the pilot harness and accepted SFRA runtime paths"
    )
    source_step_start = workflow.index(
        "- name: Check out canonical source at the exact source SHA",
        code_step_start,
    )
    code_step = workflow[code_step_start:source_step_start]

    assert "sparse-checkout:" in code_step
    assert "sparse-checkout-cone-mode: true" in code_step
    sparse_start = code_step.index("sparse-checkout:")
    sparse_end = code_step.index("sparse-checkout-cone-mode:", sparse_start)
    sparse_paths = code_step[sparse_start:sparse_end]
    assert "ГП/" not in sparse_paths

    required_paths = (
        ".github/workflows",
        "SFRA_TEST/real-materials-pilot",
        "GPT/Нейросеть/Проекты/Исполнитель 1/Сессия 1/Реализация",
        "GPT/Нейросеть/Проекты/Исполнитель 2/Сессия 1/Реализация/source",
        "GPT/Нейросеть/Проекты/Исполнитель 3/Сессия 1/Реализация/Этап Б1",
        "GPT/Нейросеть/Проекты/Исполнитель 3/Сессия 1/Реализация/Этап В1",
        "GPT/Нейросеть/Проекты/Исполнитель 3/Сессия 1/Реализация/Этап В2.2",
        "GPT/Нейросеть/Проекты/Исполнитель 3/Сессия 1/Реализация/Этап W1",
    )
    for path in required_paths:
        assert path in code_step

    assert 'test ! -e "ГП"' in workflow
    assert 'git sparse-checkout list' in workflow

    harness_job_start = workflow.index("  harness-tests:")
    harness_checkout_start = workflow.index(
        "- name: Check out only the pilot harness and workflow contract",
        harness_job_start,
    )
    harness_python_start = workflow.index(
        "- name: Set up Python",
        harness_checkout_start,
    )
    harness_checkout = workflow[harness_checkout_start:harness_python_start]
    assert "sparse-checkout:" in harness_checkout
    assert "sparse-checkout-cone-mode: true" in harness_checkout
    assert ".github" in harness_checkout
    assert "SFRA_TEST/real-materials-pilot" in harness_checkout
    assert "ГП/" not in harness_checkout
    assert 'test ! -e "ГП"' in harness_checkout

def test_manual_dispatch_runs_gq030_regressions_before_source_checkout() -> None:
    repository_root = Path(__file__).resolve().parents[2]
    workflow = (
        repository_root / ".github" / "workflows" / "sfra-w1-real-materials-pilot.yml"
    ).read_text(encoding="utf-8")

    code_checkout = workflow.index(
        "- name: Check out only the pilot harness and accepted SFRA runtime paths"
    )
    verify_code = workflow.index(
        "- name: Verify the pinned code checkout before manual source checkout",
        code_checkout,
    )
    setup = workflow.index(
        "- name: Set up Python before manual source checkout", verify_code
    )
    install = workflow.index(
        "- name: Install accepted SFRA runtime packages before manual source checkout",
        setup,
    )
    gq_gate = workflow.index(
        "- name: Verify the accepted gq-030 E2 fix before reading real materials",
        install,
    )
    source_checkout = workflow.index(
        "- name: Check out canonical source at the exact source SHA", gq_gate
    )

    assert code_checkout < verify_code < setup < install < gq_gate < source_checkout
    for step_start, step_end in (
        (setup, install),
        (install, gq_gate),
        (gq_gate, source_checkout),
    ):
        step = workflow[step_start:step_end]
        assert "if: github.event_name == 'workflow_dispatch'" in step

    for test_name in (
        "partial_fallback_keeps_unique_full_name_anchor_in_32_document_index",
        "partial_fallback_rejects_exact_name_above_rare_anchor_threshold",
        "partial_fallback_does_not_promote_unique_title_case_word_without_full_name",
        "unique_name_anchor_suppresses_unrelated_exact_group_candidates",
        "partial_fallback_keeps_unique_name_when_other_exact_terms_hit_unrelated_documents",
    ):
        assert test_name in workflow

    code_preflight = workflow[verify_code:setup]
    assert "test \"$(git rev-parse HEAD)\" = \"$CODE_SHA\"" in code_preflight
    assert 'test ! -e "ГП"' in code_preflight
    provenance_start = workflow.index(
        "- name: Verify source SHA belongs to canonical main history"
    )
    provenance = workflow[provenance_start:source_checkout]
    assert provenance_start < source_checkout
    assert "if: github.event_name == 'workflow_dispatch'" in provenance
    assert "actions/github-script@v7" in provenance
    assert '"GET /repos/{owner}/{repo}/compare/{base}...{head}"' in provenance
    assert "base: sourceSha" in provenance
    assert 'head: "main"' in provenance
    assert 'data.behind_by !== 0' in provenance
    assert "data.base_commit?.sha !== sourceSha" in provenance

    source_step = workflow[source_checkout:workflow.index(
        "- name: Verify pinned code and source checkouts", source_checkout
    )]
    assert "sparse-checkout: |\n            ГП/" in source_step
    assert "issues: write" not in workflow
    assert "permissions: {}" in workflow

    # Preserve the historical PR #505 path; manual-only preflight steps
    # must not silently alter the existing one-shot acceptance route.
    historical_condition = workflow[
        workflow.index("github.event.pull_request.number == 505"):
        workflow.index("github.event_name == 'workflow_dispatch'", workflow.index("github.event.pull_request.number == 505"))
    ]
    assert "github.event.pull_request.base.ref == 'main'" in historical_condition


def test_manual_dispatch_uses_standing_owner_authorization_without_per_sha_admin_variables() -> None:
    repository_root = Path(__file__).resolve().parents[2]
    workflow = (
        repository_root / ".github" / "workflows" / "sfra-w1-real-materials-pilot.yml"
    ).read_text(encoding="utf-8")
    readme = Path(__file__).with_name("README.md").read_text(encoding="utf-8")

    condition_start = workflow.index("    if: >-", workflow.index("  real-materials-pilot:"))
    condition_end = workflow.index("    runs-on:", condition_start)
    condition = workflow[condition_start:condition_end]

    # The standing owner authorization removes per-SHA admin variables while
    # preserving repository, main-branch and explicit read-only dispatch guards.
    assert "github.repository == 'yeatu/obsidianGP'" in condition
    assert "github.event_name == 'workflow_dispatch'" in condition
    assert "github.ref == 'refs/heads/main'" in condition
    assert "inputs.confirm_read_only == true" in condition
    assert "SFRA_W1_READONLY_PILOT_AUTHORIZED_" not in workflow
    assert "AUTHORIZED_SOURCE_SHA" not in workflow
    assert "AUTHORIZED_CODE_SHA" not in workflow

    validation_start = workflow.index(
        "- name: Validate exact manual-dispatch inputs"
    )
    code_checkout = workflow.index(
        "- name: Check out only the pilot harness and accepted SFRA runtime paths"
    )
    source_checkout = workflow.index(
        "- name: Check out canonical source at the exact source SHA"
    )
    validation = workflow[validation_start:code_checkout]
    assert validation_start < code_checkout < source_checkout
    assert "SOURCE_SHA:" in validation
    assert "CODE_SHA:" in validation
    assert "DISPATCH_REF:" in validation
    assert "CONFIRM_READ_ONLY:" in validation
    assert "[0-9a-f]{40}" in validation

    source_step = workflow[source_checkout:workflow.index(
        "- name: Verify pinned code and source checkouts", source_checkout
    )]
    assert "sparse-checkout: |\n            ГП/" in source_step
    assert "permissions: {}" in workflow
    assert "contents: read" in workflow
    assert "issues: write" not in workflow

    assert "standing authorization" in readme.lower()
    assert "per-run SHA authorization pair" in readme
    assert "source tree is never changed" in readme
    assert "SFRA_W1_READONLY_PILOT_AUTHORIZED_" not in readme
    assert "delete or clear both" not in readme



def test_scan_node_id_collisions_reuses_preflight_markdown_inventory(
    monkeypatch, tmp_path: Path
) -> None:
    import sys
    from types import ModuleType, SimpleNamespace

    source_root = tmp_path / "ГП"
    source_root.mkdir()
    source_file = source_root / "one.md"
    source_file.write_text("# one\n", encoding="utf-8")

    node = SimpleNamespace(
        local_key="one",
        parent_key=None,
        node_type="heading",
        heading_path=("one",),
        line_start=1,
        line_end=1,
        byte_start=0,
        byte_end=6,
        raw_text="# one\n",
    )

    class ParsedDocument:
        def iter_nodes(self):
            return iter((node,))

    indexer = ModuleType("sfra_indexer")
    indexer.__path__ = []
    indexer.parse_markdown = lambda _text, _path: ParsedDocument()
    indexer.read_vault_markdown_file = lambda _root, _path: "# one\\n"
    indexer.source_address_node_ids = lambda _namespace, _parsed: {"one": "final-node-id"}
    identity = ModuleType("sfra_indexer.identity")
    identity.deterministic_node_id = lambda _namespace, _node: "base-node-id"
    indexer.identity = identity
    monkeypatch.setitem(sys.modules, "sfra_indexer", indexer)
    monkeypatch.setitem(sys.modules, "sfra_indexer.identity", identity)

    def unexpected_reenumeration(_root):
        raise AssertionError("preflight Markdown inventory must be reused")

    scan_function = _RUNNER_NAMESPACE["scan_node_id_collisions"]
    monkeypatch.setitem(scan_function.__globals__, "list_markdown_files", unexpected_reenumeration)
    result = _RUNNER_NAMESPACE["scan_node_id_collisions"](source_root, [source_file])

    assert result["documents"] == 1
    assert result["nodes"] == 1
    assert result["final_unique_node_ids"] == 1


def test_list_markdown_files_rejects_parent_traversal_before_absolute(
    tmp_path: Path,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    traversal = tmp_path / "parent" / ".." / "source"

    with pytest.raises(
        PilotFailure,
        match="source root path contains a parent traversal component",
    ):
        list_markdown_files(traversal)


def test_list_markdown_files_rejects_symlinked_source_root(tmp_path: Path) -> None:
    outside_root = tmp_path / "outside"
    outside_root.mkdir()
    (outside_root / "outside.md").write_text("must not be read", encoding="utf-8")
    source_root = tmp_path / "ГП"
    source_root.symlink_to(outside_root, target_is_directory=True)

    with pytest.raises(PilotFailure, match="source root path contains a symbolic link"):
        list_markdown_files(source_root)


def test_list_markdown_files_rejects_symlinked_source_root_parent(tmp_path: Path) -> None:
    outside_parent = tmp_path / "outside-parent"
    source_root = outside_parent / "ГП"
    source_root.mkdir(parents=True)
    (source_root / "outside.md").write_text("must not be read", encoding="utf-8")
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(outside_parent, target_is_directory=True)

    with pytest.raises(PilotFailure, match="source root path contains a symbolic link"):
        list_markdown_files(linked_parent / "ГП")


def test_list_markdown_files_uses_stable_case_sensitive_tiebreak(tmp_path: Path) -> None:
    source_root = tmp_path / "ГП"
    source_root.mkdir()
    (source_root / "a.md").write_text("# lower\n", encoding="utf-8")
    (source_root / "A.md").write_text("# upper\n", encoding="utf-8")

    files = list_markdown_files(source_root)

    assert [path.relative_to(source_root).as_posix() for path in files] == [
        "A.md",
        "a.md",
    ]


def test_list_markdown_files_rejects_missing_source_root(tmp_path: Path) -> None:
    source_root = tmp_path / "missing" / "ГП"

    with pytest.raises(PilotFailure, match="source root cannot be resolved safely"):
        list_markdown_files(source_root)


@pytest.mark.parametrize("label", ["source Git checkout", "source root"])
def test_resolve_path_without_symlinks_rejects_symlinked_ancestor(
    tmp_path: Path,
    label: str,
) -> None:
    real_parent = tmp_path / "real-parent"
    source = real_parent / "checkout"
    source.mkdir(parents=True)
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent, target_is_directory=True)

    with pytest.raises(PilotFailure, match="path contains a symbolic link"):
        resolve_path_without_symlinks(linked_parent / "checkout", label)


def test_resolve_path_without_symlinks_rejects_parent_traversal_before_absolute(
    tmp_path: Path,
) -> None:
    real_parent = tmp_path / "real-parent"
    source = real_parent / "checkout"
    source.mkdir(parents=True)
    traversal = real_parent / "other" / ".." / "checkout"

    with pytest.raises(
        PilotFailure,
        match="path contains a parent traversal component",
    ):
        resolve_path_without_symlinks(traversal, "source root")


def test_resolve_path_without_symlinks_rejects_leaf_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)

    with pytest.raises(PilotFailure, match="path contains a symbolic link"):
        resolve_path_without_symlinks(linked, "source root")


def test_resolve_path_without_symlinks_normalizes_missing_path(tmp_path: Path) -> None:
    with pytest.raises(PilotFailure, match="cannot be resolved safely"):
        resolve_path_without_symlinks(tmp_path / "missing", "source root")


def _create_identity_inventory_database(
    path: Path,
    rows: list[tuple[str, str, str]],
    *,
    unique_node_ids: bool = True,
) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE documents (
                document_pk INTEGER PRIMARY KEY,
                source_path TEXT NOT NULL
            );
            CREATE TABLE structural_nodes (
                node_pk INTEGER PRIMARY KEY,
                document_pk INTEGER NOT NULL,
                node_id TEXT,
                content_hash TEXT
            );
            """
        )
        if unique_node_ids:
            connection.execute(
                "CREATE UNIQUE INDEX idx_nodes_node_id "
                "ON structural_nodes(node_id) WHERE node_id IS NOT NULL"
            )
        for source_path, node_id, content_hash in rows:
            cursor = connection.execute(
                "INSERT INTO documents(source_path) VALUES (?)",
                (source_path,),
            )
            connection.execute(
                "INSERT INTO structural_nodes(document_pk, node_id, content_hash) "
                "VALUES (?, ?, ?)",
                (cursor.lastrowid, node_id, content_hash),
            )
        connection.commit()
    finally:
        connection.close()


def test_compare_node_identity_inventories_uses_bounded_fetchmany_batches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        (
            f"document-{index:04d}.md",
            f"node-{index:04d}",
            f"sha256:{index:064x}",
        )
        for index in range(257)
    ]
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    _create_identity_inventory_database(first, rows)
    _create_identity_inventory_database(second, rows)

    compare = _RUNNER_NAMESPACE["compare_node_identity_inventories"]
    globals_ = compare.__globals__
    monkeypatch.setitem(globals_, "_NODE_IDENTITY_INVENTORY_BATCH_SIZE", 17)
    sqlite_module = globals_["sqlite3"]
    real_connect = sqlite_module.connect
    observed_batch_sizes: list[int] = []
    fetchall_calls: list[str] = []

    class CursorProxy:
        def __init__(self, cursor) -> None:
            self.cursor = cursor

        def fetchmany(self, size: int):
            observed_batch_sizes.append(size)
            return self.cursor.fetchmany(size)

        def fetchone(self):
            return self.cursor.fetchone()

        def fetchall(self):
            fetchall_calls.append("fetchall")
            raise AssertionError("the pilot must not materialize a full identity inventory")

        def close(self) -> None:
            self.cursor.close()

    class ConnectionProxy:
        def __init__(self, connection) -> None:
            self.connection = connection

        def execute(self, statement: str):
            cursor = self.connection.execute(statement)
            if statement.lstrip().upper().startswith("SELECT"):
                return CursorProxy(cursor)
            return cursor

        def close(self) -> None:
            self.connection.close()

    monkeypatch.setattr(
        sqlite_module,
        "connect",
        lambda path: ConnectionProxy(real_connect(path)),
    )

    summary = compare(first, second)

    assert summary == {
        "first_node_count": len(rows),
        "second_node_count": len(rows),
        "unique_node_ids": len(rows),
        "source_path_node_id_content_hash_inventory_matches": True,
    }
    assert observed_batch_sizes
    assert set(observed_batch_sizes) == {17}
    assert len(observed_batch_sizes) > 10
    assert fetchall_calls == []


def test_compare_node_identity_inventories_rejects_changed_hash(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    _create_identity_inventory_database(
        first,
        [("document.md", "node-1", "sha256:" + "1" * 64)],
    )
    _create_identity_inventory_database(
        second,
        [("document.md", "node-1", "sha256:" + "2" * 64)],
    )

    with pytest.raises(
        PilotFailure,
        match="produced different source-path/Node-ID/Content-Hash inventories",
    ):
        _RUNNER_NAMESPACE["compare_node_identity_inventories"](first, second)


def test_compare_node_identity_inventories_rejects_duplicate_node_ids(
    tmp_path: Path,
) -> None:
    rows = [
        ("first.md", "duplicate-node", "sha256:" + "1" * 64),
        ("second.md", "duplicate-node", "sha256:" + "2" * 64),
    ]
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    _create_identity_inventory_database(first, rows, unique_node_ids=False)
    _create_identity_inventory_database(second, rows, unique_node_ids=False)

    with pytest.raises(
        PilotFailure,
        match="persisted full-corpus E1 Node IDs are not unique",
    ):
        _RUNNER_NAMESPACE["compare_node_identity_inventories"](first, second)


def test_compare_node_identity_inventories_rejects_malformed_identity_values(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    malformed = [("document.md", "", "sha256:" + "1" * 64)]
    _create_identity_inventory_database(first, malformed)
    _create_identity_inventory_database(second, malformed)

    with pytest.raises(
        PilotFailure,
        match="contains malformed values",
    ):
        _RUNNER_NAMESPACE["compare_node_identity_inventories"](first, second)



def test_compare_node_identity_inventories_rejects_null_node_id(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    malformed = [("document.md", None, "sha256:" + "1" * 64)]
    _create_identity_inventory_database(
        first,
        malformed,  # type: ignore[arg-type]
    )
    _create_identity_inventory_database(
        second,
        malformed,  # type: ignore[arg-type]
    )

    with pytest.raises(
        PilotFailure,
        match="contains malformed values",
    ):
        _RUNNER_NAMESPACE["compare_node_identity_inventories"](first, second)
