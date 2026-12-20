from __future__ import annotations

import json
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
        "- name: Install pinned SFRA runtime packages before manual source checkout",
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
    indexer.source_address_node_ids = lambda _namespace, _parsed: {"one": "node_" + "b" * 64}
    identity = ModuleType("sfra_indexer.identity")
    identity.deterministic_node_id = lambda _namespace, _node: "node_" + "c" * 64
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
    assert result["base_address_duplicate_count"] == 0
    assert result["disambiguated_node_count"] == 0
    assert result["colliding_documents"] == []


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


def test_snapshot_database_hash_uses_fixed_size_reads_without_read_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    database = tmp_path / "snapshot.sqlite"
    payload = (b"synthetic-snapshot-page-" * 50_000) + b"tail"
    database.write_bytes(payload)

    def forbidden_read_bytes(_path):
        raise AssertionError("snapshot database hashing must not materialize the full file")

    monkeypatch.setattr(Path, "read_bytes", forbidden_read_bytes)
    real_open = Path.open
    read_sizes = []

    class FixedReadGuard:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def read(self, size=-1):
            read_sizes.append(size)
            assert 0 < size <= _RUNNER_NAMESPACE["_HASH_READ_CHUNK_BYTES"]
            return self.handle.read(size)

    monkeypatch.setattr(
        Path,
        "open",
        lambda path, *args, **kwargs: FixedReadGuard(real_open(path, *args, **kwargs)),
    )

    assert _RUNNER_NAMESPACE["sha256_file_streaming"](database) == (
        "sha256:" + hashlib.sha256(payload).hexdigest()
    )
    assert len(read_sizes) >= 2
    assert all(size == _RUNNER_NAMESPACE["_HASH_READ_CHUNK_BYTES"] for size in read_sizes)




def test_node_identity_inventory_streams_sorted_rows_without_fetchall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import sqlite3

    database = tmp_path / "identity.sqlite"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE documents (
            document_pk INTEGER PRIMARY KEY,
            source_path TEXT NOT NULL UNIQUE
        );
        CREATE TABLE structural_nodes (
            node_pk INTEGER PRIMARY KEY,
            document_pk INTEGER NOT NULL,
            node_id TEXT,
            content_hash TEXT NOT NULL
        );
        CREATE UNIQUE INDEX idx_nodes_node_id
            ON structural_nodes(node_id) WHERE node_id IS NOT NULL;
        INSERT INTO documents(document_pk, source_path)
            VALUES (1, 'z-last.md'), (2, 'a-first.md');
        INSERT INTO structural_nodes(node_pk, document_pk, node_id, content_hash)
            VALUES
                (1, 1, 'node_' || printf('%064d', 1), 'sha256:' || printf('%064d', 1)),
                (2, 2, 'node_' || printf('%064d', 2), 'sha256:' || printf('%064d', 2));
        """
    )
    plan = connection.execute(
        """
        EXPLAIN QUERY PLAN
        SELECT documents.source_path, structural_nodes.node_id,
               structural_nodes.content_hash
        FROM structural_nodes INDEXED BY idx_nodes_node_id
        JOIN documents USING (document_pk)
        WHERE structural_nodes.node_id IS NOT NULL
        ORDER BY structural_nodes.node_id
        """
    ).fetchall()
    plan_details = [row[3] for row in plan]
    assert any("USING INDEX idx_nodes_node_id" in detail for detail in plan_details)
    assert not any("TEMP B-TREE" in detail for detail in plan_details)
    connection.commit()
    connection.close()

    real_connect = sqlite3.connect

    class CursorWithoutFetchall:
        def __init__(self, cursor):
            self._cursor = cursor

        def __iter__(self):
            return iter(self._cursor)

        def fetchone(self):
            return self._cursor.fetchone()

    class ConnectionWithoutFetchall:
        def __init__(self, connection):
            self._connection = connection

        def execute(self, *args, **kwargs):
            return CursorWithoutFetchall(self._connection.execute(*args, **kwargs))

        def close(self):
            self._connection.close()

    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda *args, **kwargs: ConnectionWithoutFetchall(
            real_connect(*args, **kwargs)
        ),
    )

    # The digest is ordered by the verified unique Node ID index, not by
    # source path. These fixtures deliberately make the two orders disagree.
    rows = (
        ("z-last.md", "node_" + "0" * 63 + "1", "sha256:" + "0" * 63 + "1"),
        ("a-first.md", "node_" + "0" * 63 + "2", "sha256:" + "0" * 63 + "2"),
    )
    digest = hashlib.sha256()
    digest.update(b"sfra-source-path-node-id-content-hash-inventory-v1\0")
    digest.update(len(rows).to_bytes(8, "big"))
    for row in rows:
        for value in row:
            encoded = value.encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)

    result = _RUNNER_NAMESPACE["load_node_identity_inventory"](database)

    assert result == {
        "node_count": 2,
        "unique_node_ids": 2,
        "sha256": "sha256:" + digest.hexdigest(),
    }




def test_node_identity_inventory_python_heap_is_bounded_for_large_row_counts(
    tmp_path: Path,
) -> None:
    import sqlite3
    import tracemalloc

    database = tmp_path / "large-identity.sqlite"
    row_count = 40_000
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE documents (
            document_pk INTEGER PRIMARY KEY,
            source_path TEXT NOT NULL UNIQUE
        );
        CREATE TABLE structural_nodes (
            node_pk INTEGER PRIMARY KEY,
            document_pk INTEGER NOT NULL,
            node_id TEXT,
            content_hash TEXT NOT NULL
        );
        CREATE UNIQUE INDEX idx_nodes_node_id
            ON structural_nodes(node_id) WHERE node_id IS NOT NULL;
        INSERT INTO documents(document_pk, source_path) VALUES (1, 'corpus.md');
        """
    )
    connection.executemany(
        """
        INSERT INTO structural_nodes(node_pk, document_pk, node_id, content_hash)
        VALUES (?, 1, ?, ?)
        """,
        (
            (index, f"node_{index:064x}", "sha256:" + f"{index:064x}")
            for index in range(1, row_count + 1)
        ),
    )
    connection.commit()
    connection.close()

    tracemalloc.start()
    try:
        result = _RUNNER_NAMESPACE["load_node_identity_inventory"](database)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result["node_count"] == row_count
    assert result["unique_node_ids"] == row_count
    # A list/tuple inventory or a Python-wide Node ID set would exceed this
    # budget at 40k rows. This measures Python allocations, not SQLite RSS.
    assert peak < 2 * 1024 * 1024




def test_node_id_collision_preflight_bounds_python_heap_across_many_documents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import sys
    import tracemalloc
    from types import ModuleType, SimpleNamespace

    source_root = tmp_path / "ГП"
    source_root.mkdir()
    document_count = 400
    nodes_per_document = 64
    markdown_files = [
        source_root / f"document-{index:04d}.md"
        for index in range(document_count)
    ]

    class ParsedDocument:
        def __init__(self, relative_path: str) -> None:
            self.nodes = [
                SimpleNamespace(
                    local_key=f"{relative_path}#node-{index:03d}",
                    parent_key=None,
                    node_type="paragraph",
                    heading_path=(),
                    line_start=index + 1,
                    line_end=index + 1,
                    byte_start=index,
                    byte_end=index + 1,
                    raw_text=f"synthetic node {relative_path} {index}",
                )
                for index in range(nodes_per_document)
            ]

        def iter_nodes(self):
            return iter(self.nodes)

    indexer = ModuleType("sfra_indexer")
    indexer.__path__ = []
    indexer.read_vault_markdown_file = lambda _root, relative: relative
    indexer.parse_markdown = lambda _raw, relative: ParsedDocument(relative)

    def deterministic_node_id(_namespace, node):
        # The first two nodes deliberately collide within each document. The
        # source-address resolver disambiguates them using their source path.
        if node.local_key.endswith("#node-000") or node.local_key.endswith("#node-001"):
            return "node_" + "a" * 64
        return "node_" + hashlib.sha256(node.local_key.encode("utf-8")).hexdigest()

    def source_address_node_ids(namespace, parsed):
        return {
            node.local_key: "node_" + hashlib.sha256(
                (namespace + "/" + node.local_key).encode("utf-8")
            ).hexdigest()
            for node in parsed.nodes
        }

    identity = ModuleType("sfra_indexer.identity")
    identity.deterministic_node_id = deterministic_node_id
    indexer.source_address_node_ids = source_address_node_ids
    monkeypatch.setitem(sys.modules, "sfra_indexer", indexer)
    monkeypatch.setitem(sys.modules, "sfra_indexer.identity", identity)

    tracemalloc.start()
    try:
        result = _RUNNER_NAMESPACE["scan_node_id_collisions"](
            source_root,
            markdown_files,
        )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result["documents"] == document_count
    assert result["nodes"] == document_count * nodes_per_document
    assert result["base_address_duplicate_count"] == document_count * 2
    assert result["disambiguated_node_count"] == document_count * 2
    assert result["colliding_documents"] == [
        path.name for path in markdown_files
    ]
    assert "final_unique_node_ids" not in result
    assert "collisions" not in result
    # A global set of 25,600 final IDs or a per-node collision report would
    # exceed this Python-heap budget. Per-document parse maps are released
    # before the next source document is inspected.
    assert peak < 1 * 1024 * 1024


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
    assert "sparse-checkout: |\n            /ГП/" in source_step
    assert "sparse-checkout-cone-mode: false" in source_step
    assert 'test "$source_sparse_paths" = "/ГП/"' in workflow
    assert 'test -z "$unexpected_source_entries"' in workflow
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
    assert "sparse-checkout: |\n            /ГП/" in source_step
    assert "sparse-checkout-cone-mode: false" in source_step
    assert 'test "$source_sparse_paths" = "/ГП/"' in workflow
    assert 'test -z "$unexpected_source_entries"' in workflow
    assert "permissions: {}" in workflow
    assert "contents: read" in workflow
    assert "issues: write" not in workflow

    assert "standing authorization" in readme.lower()
    assert "per-run SHA authorization pair" in readme
    assert "source tree is never changed" in readme
    assert "SFRA_W1_READONLY_PILOT_AUTHORIZED_" not in readme
    assert "delete or clear both" not in readme





def test_scan_node_id_collisions_rejects_line_explosion_before_markdown_parse(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import sys
    from types import ModuleType

    source_root = tmp_path / "ГП"
    source_root.mkdir()
    source_file = source_root / "overlong.md"
    source_file.write_text("synthetic", encoding="utf-8")

    indexer = ModuleType("sfra_indexer")
    indexer.__path__ = []
    indexer.read_vault_markdown_file = lambda _root, _relative: (
        "\n" * (_RUNNER_NAMESPACE["_MAX_MARKDOWN_LINES_PER_DOCUMENT"] + 1)
    )

    def unexpected_parse(*_args, **_kwargs):
        raise AssertionError("line-count limit must run before Markdown parsing")

    indexer.parse_markdown = unexpected_parse
    indexer.source_address_node_ids = unexpected_parse
    identity = ModuleType("sfra_indexer.identity")
    identity.deterministic_node_id = unexpected_parse
    monkeypatch.setitem(sys.modules, "sfra_indexer", indexer)
    monkeypatch.setitem(sys.modules, "sfra_indexer.identity", identity)

    with pytest.raises(PilotFailure, match="line-count limit"):
        _RUNNER_NAMESPACE["scan_node_id_collisions"](source_root, [source_file])




def test_scan_node_id_collisions_caps_nodes_in_one_document_before_identity_maps(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import sys
    from types import ModuleType, SimpleNamespace

    source_root = tmp_path / "ГП"
    source_root.mkdir()
    source_file = source_root / "many-nodes.md"
    source_file.write_text("# bounded\n", encoding="utf-8")
    node_limit = _RUNNER_NAMESPACE["_MAX_NODES_PER_DOCUMENT"]
    observed = {"yielded": 0}

    class ParsedDocument:
        def iter_nodes(self):
            for index in range(node_limit + 1):
                observed["yielded"] += 1
                yield SimpleNamespace(local_key=f"synthetic-{index}")

    indexer = ModuleType("sfra_indexer")
    indexer.__path__ = []
    indexer.read_vault_markdown_file = lambda _root, _relative: "# bounded\n"
    indexer.parse_markdown = lambda _text, _relative: ParsedDocument()

    def unexpected_identity(*_args, **_kwargs):
        raise AssertionError("node-count limit must run before identity map construction")

    indexer.source_address_node_ids = unexpected_identity
    identity = ModuleType("sfra_indexer.identity")
    identity.deterministic_node_id = unexpected_identity
    monkeypatch.setitem(sys.modules, "sfra_indexer", indexer)
    monkeypatch.setitem(sys.modules, "sfra_indexer.identity", identity)

    with pytest.raises(PilotFailure, match="structural-node limit"):
        _RUNNER_NAMESPACE["scan_node_id_collisions"](source_root, [source_file])

    assert observed["yielded"] == node_limit + 1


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
    indexer.source_address_node_ids = lambda _namespace, _parsed: {
        "one": "node_" + "b" * 64
    }
    identity = ModuleType("sfra_indexer.identity")
    identity.deterministic_node_id = lambda _namespace, _node: "node_" + "c" * 64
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
    assert result["base_address_duplicate_count"] == 0
    assert result["disambiguated_node_count"] == 0
    assert result["colliding_documents"] == []
    assert "final_unique_node_ids" not in result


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

@pytest.mark.parametrize(
    ("mutation", "expected_message"),
    [
        ("missing-index", "lacks its canonical unique Node ID index"),
        ("wrong-index-column", "lacks its canonical unique Node ID index"),
        ("narrow-index-predicate", "lacks its canonical unique Node ID index"),
        ("null-node-id", "contains missing Node IDs"),
        ("malformed-content-hash", "contains malformed values"),
        ("malformed-node-id", "contains malformed values"),
        ("unsafe-source-path", "contains malformed values"),
        ("drive-prefixed-source-path", "contains malformed values"),
        ("nul-source-path", "contains malformed values"),
        ("orphan-document", "contains unlinked or missing rows"),
    ],
)
def test_node_identity_inventory_fails_closed_on_malformed_database_identity(
    tmp_path: Path,
    mutation: str,
    expected_message: str,
) -> None:
    import sqlite3

    database = tmp_path / "identity-invalid.sqlite"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE documents (
            document_pk INTEGER PRIMARY KEY,
            source_path TEXT NOT NULL UNIQUE
        );
        CREATE TABLE structural_nodes (
            node_pk INTEGER PRIMARY KEY,
            document_pk INTEGER NOT NULL,
            node_id TEXT,
            content_hash TEXT NOT NULL
        );
        """
    )
    if mutation == "wrong-index-column":
        connection.execute(
            "CREATE UNIQUE INDEX idx_nodes_node_id "
            "ON structural_nodes(document_pk) WHERE document_pk IS NOT NULL"
        )
    elif mutation == "narrow-index-predicate":
        connection.execute(
            "CREATE UNIQUE INDEX idx_nodes_node_id "
            "ON structural_nodes(node_id) WHERE node_id LIKE 'node_valid%'"
        )
    elif mutation != "missing-index":
        connection.execute(
            "CREATE UNIQUE INDEX idx_nodes_node_id "
            "ON structural_nodes(node_id) WHERE node_id IS NOT NULL"
        )

    content_hash = (
        "sha256:invalid"
        if mutation == "malformed-content-hash"
        else "sha256:" + "a" * 64
    )
    if mutation in {"wrong-index-column", "narrow-index-predicate"}:
        connection.executemany(
            "INSERT INTO documents(document_pk, source_path) VALUES (?, ?)",
            [(1, "first.md"), (2, "second.md")],
        )
        duplicate_node_id = (
            "node_" + "a" * 64
            if mutation == "wrong-index-column"
            else "node_" + "b" * 64
        )
        connection.executemany(
            "INSERT INTO structural_nodes(node_pk, document_pk, node_id, content_hash) "
            "VALUES (?, ?, ?, ?)",
            [
                (1, 1, duplicate_node_id, content_hash),
                (2, 2, duplicate_node_id, content_hash),
            ],
        )
    else:
        source_path = {
            "unsafe-source-path": "../outside.md",
            "drive-prefixed-source-path": "C:/outside.md",
            "nul-source-path": "inside\x00.md",
        }.get(mutation, "inside.md")
        document_pk = 999 if mutation == "orphan-document" else 1
        connection.execute(
            "INSERT INTO documents(document_pk, source_path) VALUES (?, ?)",
            (1, source_path),
        )
        node_id = (
            None if mutation == "null-node-id"
            else "not-a-canonical-node-id" if mutation == "malformed-node-id"
            else "node_" + "a" * 64
        )
        connection.execute(
            "INSERT INTO structural_nodes(node_pk, document_pk, node_id, content_hash) "
            "VALUES (1, ?, ?, ?)",
            (document_pk, node_id, content_hash),
        )
    connection.commit()
    connection.close()

    with pytest.raises(PilotFailure, match=expected_message):
        _RUNNER_NAMESPACE["load_node_identity_inventory"](database)



@pytest.mark.parametrize(
    ("target_in_b1", "target_in_w1", "content_status", "expected_message"),
    [
        (False, True, "included", "not included in the B1 Context Pack"),
        (True, False, "included", "not included in the W1 search projection"),
        (True, True, "budget_deferred", "does not expose included content"),
    ],
)


@pytest.mark.parametrize(
    ("mutation", "expected_message"),
    [
        ("missing-index", "lacks its canonical unique Node ID index"),
        ("wrong-index-column", "lacks its canonical unique Node ID index"),
        ("narrow-index-predicate", "lacks its canonical unique Node ID index"),
        ("null-node-id", "contains missing Node IDs"),
        ("malformed-content-hash", "contains malformed values"),
        ("malformed-node-id", "contains malformed values"),
        ("unsafe-source-path", "contains malformed values"),
        ("drive-prefixed-source-path", "contains malformed values"),
        ("nul-source-path", "contains malformed values"),
        ("orphan-document", "contains unlinked or missing rows"),
    ],
)
def test_node_identity_inventory_fails_closed_on_malformed_database_identity(
    tmp_path: Path,
    mutation: str,
    expected_message: str,
) -> None:
    import sqlite3

    database = tmp_path / "identity-invalid.sqlite"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE documents (
            document_pk INTEGER PRIMARY KEY,
            source_path TEXT NOT NULL UNIQUE
        );
        CREATE TABLE structural_nodes (
            node_pk INTEGER PRIMARY KEY,
            document_pk INTEGER NOT NULL,
            node_id TEXT,
            content_hash TEXT NOT NULL
        );
        """
    )
    if mutation == "wrong-index-column":
        connection.execute(
            "CREATE UNIQUE INDEX idx_nodes_node_id "
            "ON structural_nodes(document_pk) WHERE document_pk IS NOT NULL"
        )
    elif mutation == "narrow-index-predicate":
        connection.execute(
            "CREATE UNIQUE INDEX idx_nodes_node_id "
            "ON structural_nodes(node_id) WHERE node_id LIKE 'node_valid%'"
        )
    elif mutation != "missing-index":
        connection.execute(
            "CREATE UNIQUE INDEX idx_nodes_node_id "
            "ON structural_nodes(node_id) WHERE node_id IS NOT NULL"
        )

    content_hash = (
        "sha256:invalid"
        if mutation == "malformed-content-hash"
        else "sha256:" + "a" * 64
    )
    if mutation in {"wrong-index-column", "narrow-index-predicate"}:
        connection.executemany(
            "INSERT INTO documents(document_pk, source_path) VALUES (?, ?)",
            [(1, "first.md"), (2, "second.md")],
        )
        duplicate_node_id = (
            "node_" + "a" * 64
            if mutation == "wrong-index-column"
            else "node_" + "b" * 64
        )
        connection.executemany(
            "INSERT INTO structural_nodes(node_pk, document_pk, node_id, content_hash) "
            "VALUES (?, ?, ?, ?)",
            [
                (1, 1, duplicate_node_id, content_hash),
                (2, 2, duplicate_node_id, content_hash),
            ],
        )
    else:
        source_path = {
            "unsafe-source-path": "../outside.md",
            "drive-prefixed-source-path": "C:/outside.md",
            "nul-source-path": "inside\x00.md",
        }.get(mutation, "inside.md")
        document_pk = 999 if mutation == "orphan-document" else 1
        connection.execute(
            "INSERT INTO documents(document_pk, source_path) VALUES (?, ?)",
            (1, source_path),
        )
        node_id = (
            None if mutation == "null-node-id"
            else "not-a-canonical-node-id" if mutation == "malformed-node-id"
            else "node_" + "a" * 64
        )
        connection.execute(
            "INSERT INTO structural_nodes(node_pk, document_pk, node_id, content_hash) "
            "VALUES (1, ?, ?, ?)",
            (document_pk, node_id, content_hash),
        )
    connection.commit()
    connection.close()

    with pytest.raises(PilotFailure, match=expected_message):
        _RUNNER_NAMESPACE["load_node_identity_inventory"](database)



@pytest.mark.parametrize(
    ("target_in_b1", "target_in_w1", "content_status", "expected_message"),
    [
        (False, True, "included", "not included in the B1 Context Pack"),
        (True, False, "included", "not included in the W1 search projection"),
        (True, True, "budget_deferred", "does not expose included content"),
    ],
)

