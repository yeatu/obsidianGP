from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
import runpy
import sys
from types import ModuleType, SimpleNamespace


_RUNNER = Path(__file__).with_name("run.py")
_RUNNER_NAMESPACE = runpy.run_path(str(_RUNNER))
extract_json_section = _RUNNER_NAMESPACE["extract_json_section"]
validate_full_commit_sha = _RUNNER_NAMESPACE["validate_full_commit_sha"]
PilotFailure = _RUNNER_NAMESPACE["PilotFailure"]
format_failure_report = _RUNNER_NAMESPACE["format_failure_report"]
set_pilot_diagnostic_context = _RUNNER_NAMESPACE["set_pilot_diagnostic_context"]
set_pilot_diagnostic_phase = _RUNNER_NAMESPACE["set_pilot_diagnostic_phase"]
set_pilot_candidate_counts = _RUNNER_NAMESPACE["set_pilot_candidate_counts"]
format_query_summary_row = _RUNNER_NAMESPACE["format_query_summary_row"]
format_w1_offline_summary_row = _RUNNER_NAMESPACE["format_w1_offline_summary_row"]
count_completed_search_read_pairs = _RUNNER_NAMESPACE["count_completed_search_read_pairs"]
list_markdown_files = _RUNNER_NAMESPACE["list_markdown_files"]
validate_expected_pilot_source_paths = _RUNNER_NAMESPACE["validate_expected_pilot_source_paths"]
build_pilot_case_specs = _RUNNER_NAMESPACE["build_pilot_case_specs"]
validate_semantic_case_specs = _RUNNER_NAMESPACE["validate_semantic_case_specs"]
resolve_path_without_symlinks = _RUNNER_NAMESPACE["resolve_path_without_symlinks"]


def test_pilot_adapter_uses_production_search_limit_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class Dummy:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

    class FakeE2SearchAdapter:
        def __init__(
            self,
            *_args,
            search_call=None,
            search_limit: int = 100,
            **_kwargs,
        ) -> None:
            captured["search_limit"] = search_limit
            captured["search_call"] = search_call

    def fake_module(name: str, **attributes):
        module = ModuleType(name)
        for key, value in attributes.items():
            setattr(module, key, value)
        return module

    indexer = fake_module(
        "sfra_indexer",
        read_source_scope=lambda *_args: [],
        resolve_current_node=lambda *_args: None,
    )
    search_package = fake_module("sfra_search")
    search_package.__path__ = []
    search_runtime = fake_module(
        "sfra_search.runtime",
        search_structural_database=lambda *_args, **_kwargs: None,
    )
    context_builder = fake_module(
        "sfra_context_builder",
        ContextBuilder=Dummy,
        TiktokenCounter=Dummy,
    )
    integrations = fake_module(
        "sfra_context_integrations",
        E1DependencyResolver=Dummy,
        E1SourceReader=Dummy,
        E2SearchAdapter=FakeE2SearchAdapter,
        SearchVaultService=Dummy,
    )
    integrations.__path__ = []
    pipeline = fake_module(
        "sfra_context_integrations.pipeline",
        ContextIntegrationPipeline=Dummy,
        SourceReadRequest=Dummy,
    )

    for name, module in (
        ("sfra_indexer", indexer),
        ("sfra_search", search_package),
        ("sfra_search.runtime", search_runtime),
        ("sfra_context_builder", context_builder),
        ("sfra_context_integrations", integrations),
        ("sfra_context_integrations.pipeline", pipeline),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    result = _RUNNER_NAMESPACE["make_runtime"](object())

    assert len(result) == 4
    assert captured["search_limit"] == 100
    assert callable(captured["search_call"])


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



@pytest.mark.parametrize("line_ending", ["\n", "\r\n"])
def test_extract_json_section_ignores_triple_backticks_inside_json_strings(
    line_ending: str,
) -> None:
    payload = {
        "content_status": "included",
        "items": [{"raw_text": "A literal " + chr(96) * 3 + " fence marker inside source text."}],
    }
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).replace("\n", line_ending)
    comment = line_ending.join([
        "SFRA source content v1",
        chr(96) * 3 + "json",
        encoded,
        chr(96) * 3,
        "",
    ])

    assert extract_json_section(comment, "SFRA source content v1") == payload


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
    assert 'git -c core.quotePath=false sparse-checkout list' in workflow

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
    assert 'for forbidden in "ГП" "sfra-state"; do' in harness_checkout
    assert '[[ -e "$forbidden" || -L "$forbidden" ]]' in harness_checkout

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
    assert "actions/github-script@ed597411d8f924073f98dfc5c65a23a2325f34cd" in provenance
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
    assert "issues: write" not in workflow
    assert "permissions: {}" in workflow

    # Real source access is only available to manual dispatch on canonical main.
    condition_start = workflow.index("    if: >-", workflow.index("  real-materials-pilot:"))
    condition_end = workflow.index("    runs-on:", condition_start)
    condition = workflow[condition_start:condition_end]
    assert "github.event_name == 'workflow_dispatch'" in condition
    assert "github.ref == 'refs/heads/main'" in condition
    assert "inputs.confirm_read_only == true" in condition
    assert "github.event.pull_request" not in condition
    assert "pull_request" not in condition
    real_job = workflow[workflow.index("  real-materials-pilot:"):workflow.index("  harness-tests:")]
    assert "github.event.pull_request" not in real_job
    assert "historical PR pilot" not in real_job
    assert "ref: ${{ github.sha }}" in real_job
    assert "ref: ${{ inputs.source_sha }}" in real_job
    assert "SFRA_SOURCE_SHA: ${{ inputs.source_sha }}" in real_job
    assert "SFRA_CODE_SHA: ${{ github.sha }}" in real_job


def test_manual_source_checkout_is_anchored_to_the_exact_vault_allowlist() -> None:
    repository_root = Path(__file__).resolve().parents[2]
    workflow = (
        repository_root / ".github" / "workflows" / "sfra-w1-real-materials-pilot.yml"
    ).read_text(encoding="utf-8")

    source_checkout = workflow.index(
        "- name: Check out canonical source at the exact source SHA"
    )
    verify_checkout = workflow.index(
        "- name: Verify pinned code and source checkouts",
        source_checkout,
    )
    source_step = workflow[source_checkout:verify_checkout]
    verify_step = workflow[verify_checkout:workflow.index(
        "- name: Run real-materials pilot", verify_checkout
    )]

    assert "sparse-checkout: |\n            /ГП/" in source_step
    assert "sparse-checkout-cone-mode: false" in source_step
    assert 'source_sparse_paths="$(git -C source-checkout sparse-checkout list)"' in verify_step
    assert 'test "$source_sparse_paths" = "/ГП/"' in verify_step
    assert (
        "find source-checkout -mindepth 1 -maxdepth 1 ! -name .git ! -name ГП -print -quit"
        in verify_step
    )
    assert 'test -z "$unexpected_source_entries"' in verify_step
    assert 'test ! -e "source-checkout/sfra-state"' in verify_step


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
    indexer.read_vault_markdown_file = lambda _root, _path: "# one\n"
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

def _expected_colliding_document_digest(paths: list[str]) -> str:
    import hashlib

    digest = hashlib.sha256()
    digest.update(b"sfra-pilot-colliding-documents-v1\\0")
    for path in paths:
        encoded = path.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    digest.update(len(paths).to_bytes(8, "big"))
    return "sha256:" + digest.hexdigest()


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
    assert result["colliding_document_count"] == document_count
    assert result["colliding_documents_truncated"] is False
    assert result["colliding_documents_sha256"] == _expected_colliding_document_digest(
        [path.name for path in markdown_files]
    )
    assert "final_unique_node_ids" not in result
    assert "collisions" not in result
    # A global set of 25,600 final IDs or a per-node collision report would
    # exceed this Python-heap budget. Per-document parse maps are released
    # before the next source document is inspected.
    assert peak < 1 * 1024 * 1024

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
        ("c1-source-path", "contains malformed values"),
        ("del-source-path", "contains malformed values"),
        ("trimmed-source-path", "contains malformed values"),
        ("overlong-source-path", "contains malformed values"),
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
            "c1-source-path": "inside" + chr(0x85) + ".md",
            "del-source-path": "inside" + chr(0x7F) + ".md",
            "trimmed-source-path": " inside.md",
            "overlong-source-path": "x" * 4097,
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
    ("exception_type", "expected_code"),
    [
        (PilotFailure, "PILOT_VALIDATION_FAILED"),
        (sqlite3.IntegrityError, "DATABASE_ERROR"),
        (OSError, "FILESYSTEM_ERROR"),
        (AttributeError, "INVALID_RUNTIME_INPUT"),
        (KeyError, "INVALID_RUNTIME_INPUT"),
        (TypeError, "INVALID_RUNTIME_INPUT"),
        (ValueError, "INVALID_RUNTIME_INPUT"),
        (RuntimeError, "UNEXPECTED_RUNTIME_ERROR"),
    ],
)
def test_failure_report_never_serializes_exception_or_cause_details(
    exception_type, expected_code
) -> None:
    source_marker = "SOURCE_SECRET_MARKER_DO_NOT_LOG"
    cause_marker = "SOURCE_CAUSE_MARKER_DO_NOT_LOG"
    error = exception_type(source_marker)
    error.__cause__ = RuntimeError(cause_marker)

    report = format_failure_report(error)

    assert source_marker not in report
    assert cause_marker not in report
    assert json.loads(report) == {
        "status": "failed",
        "error_code": expected_code,
        "stage": "startup",
    }



@pytest.mark.parametrize(
    ("stored_path", "stored_node_id", "stored_hash", "matches"),
    [
        (
            "note.md",
            "node_" + "a" * 64,
            "sha256:" + __import__("hashlib").sha256(b"# note\n").hexdigest(),
            True,
        ),
        (
            "note.md",
            "node_" + "b" * 64,
            "sha256:" + __import__("hashlib").sha256(b"# note\n").hexdigest(),
            False,
        ),
        (
            "note.md",
            "node_" + "a" * 64,
            "sha256:" + "c" * 64,
            False,
        ),
        (
            "other.md",
            "node_" + "a" * 64,
            "sha256:" + __import__("hashlib").sha256(b"# note\n").hexdigest(),
            False,
        ),
    ],
)
def test_source_identity_inventory_must_match_persisted_node_id_path_and_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored_path: str,
    stored_node_id: str,
    stored_hash: str,
    matches: bool,
) -> None:
    import sqlite3
    import sys
    from types import ModuleType, SimpleNamespace

    source_root = tmp_path / "ГП"
    source_root.mkdir()
    source_file = source_root / "note.md"
    source_file.write_text("# note\n", encoding="utf-8")
    database = tmp_path / "identity.sqlite"
    connection = sqlite3.connect(database)
    try:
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
            INSERT INTO documents(document_pk, source_path) VALUES (1, 'PLACEHOLDER');
            """.replace("PLACEHOLDER", stored_path)
        )
        connection.execute(
            "INSERT INTO structural_nodes(document_pk, node_id, content_hash) VALUES (1, ?, ?)",
            (stored_node_id, stored_hash),
        )
        connection.commit()
    finally:
        connection.close()

    node = SimpleNamespace(local_key="note#root", raw_text="# note\n")

    class ParsedDocument:
        def iter_nodes(self):
            return iter((node,))

    indexer = ModuleType("sfra_indexer")
    indexer.__path__ = []
    indexer.read_vault_markdown_file = lambda _root, _relative: "# note\n"
    indexer.parse_markdown = lambda _text, _path: ParsedDocument()
    indexer.source_address_node_ids = lambda _namespace, _parsed: {
        "note#root": "node_" + "a" * 64
    }
    monkeypatch.setitem(sys.modules, "sfra_indexer", indexer)

    verify = _RUNNER_NAMESPACE["verify_source_node_identity_inventory"]
    if matches:
        assert verify(database, source_root, [source_file]) == 1
    else:
        with pytest.raises(PilotFailure, match="persisted E1 identity does not match"):
            verify(database, source_root, [source_file])

def test_node_id_collision_report_bounds_paths_for_large_collision_sets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import sys
    import tracemalloc
    from types import ModuleType, SimpleNamespace

    source_root = tmp_path / "ГП"
    source_root.mkdir()
    document_count = 20_000
    markdown_files = [
        source_root / f"document-{index:05d}.md"
        for index in range(document_count)
    ]

    class ParsedDocument:
        def __init__(self, relative_path: str) -> None:
            self.nodes = [
                SimpleNamespace(local_key=f"{relative_path}#node-{index}")
                for index in range(2)
            ]

        def iter_nodes(self):
            return iter(self.nodes)

    indexer = ModuleType("sfra_indexer")
    indexer.__path__ = []
    indexer.read_vault_markdown_file = lambda _root, relative: relative
    indexer.parse_markdown = lambda _raw, relative: ParsedDocument(relative)

    def deterministic_node_id(_namespace, _node):
        return "node_" + "a" * 64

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

    sample_limit = _RUNNER_NAMESPACE["_MAX_COLLIDING_DOCUMENT_SAMPLES"]
    assert sample_limit == 512
    assert result["documents"] == document_count
    assert result["nodes"] == document_count * 2
    assert result["colliding_document_count"] == document_count
    assert result["colliding_documents_truncated"] is True
    assert result["colliding_documents"] == [
        path.name for path in markdown_files[:sample_limit]
    ]
    assert result["colliding_documents_sha256"] == _expected_colliding_document_digest(
        [path.name for path in markdown_files]
    )
    # The full set is represented by a streaming digest and count. Only the
    # first fixed-size sample is retained in Python memory.
    assert peak < 1 * 1024 * 1024


def test_scan_node_id_collisions_rejects_overlong_path_before_source_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import sys
    from types import ModuleType

    source_root = tmp_path / "ГП"
    source_root.mkdir()
    source_file = source_root / "overlong-path.md"

    indexer = ModuleType("sfra_indexer")
    indexer.__path__ = []

    def unexpected_read(*_args, **_kwargs):
        raise AssertionError("source read must not happen before the path-byte preflight")

    indexer.read_vault_markdown_file = unexpected_read
    indexer.parse_markdown = unexpected_read
    indexer.source_address_node_ids = unexpected_read
    identity = ModuleType("sfra_indexer.identity")
    identity.deterministic_node_id = unexpected_read
    monkeypatch.setitem(sys.modules, "sfra_indexer", indexer)
    monkeypatch.setitem(sys.modules, "sfra_indexer.identity", identity)
    scan_function = _RUNNER_NAMESPACE["scan_node_id_collisions"]
    monkeypatch.setitem(scan_function.__globals__, "_MAX_SOURCE_PATH_BYTES", 8)

    with pytest.raises(PilotFailure, match="source path exceeds the configured byte limit"):
        scan_function(source_root, [source_file])


@pytest.mark.parametrize(
    "relative_path",
    [
        "../outside.md",
        "C:/outside.md",
        " leading.md",
        "trailing.md ",
        r"folder\backslash.md",
        "folder/" + chr(0x01) + "note.md",
        "folder/" + chr(0x7F) + "note.md",
        "folder/" + chr(0x85) + "note.md",
        "folder/" + chr(0x9F) + "note.md",
    ],
)
def test_scan_node_id_collisions_rejects_noncanonical_paths_before_source_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    relative_path: str,
) -> None:
    import sys
    from types import ModuleType

    source_root = tmp_path / "ГП"
    source_root.mkdir()
    source_file = source_root / relative_path

    indexer = ModuleType("sfra_indexer")
    indexer.__path__ = []

    def unexpected_read(*_args, **_kwargs):
        raise AssertionError("noncanonical source path must be rejected before source read")

    indexer.read_vault_markdown_file = unexpected_read
    indexer.parse_markdown = unexpected_read
    indexer.source_address_node_ids = unexpected_read
    identity = ModuleType("sfra_indexer.identity")
    identity.deterministic_node_id = unexpected_read
    monkeypatch.setitem(sys.modules, "sfra_indexer", indexer)
    monkeypatch.setitem(sys.modules, "sfra_indexer.identity", identity)

    with pytest.raises(
        PilotFailure,
        match="source path is not a canonical relative POSIX path",
    ):
        _RUNNER_NAMESPACE["scan_node_id_collisions"](source_root, [source_file])



def test_scan_node_id_collisions_rejects_utf8_byte_overflow_before_source_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import sys
    from types import ModuleType

    source_root = tmp_path / "ГП"
    source_root.mkdir()
    # Six Unicode characters encode to nine UTF-8 bytes, isolating the byte
    # ceiling from the independent character-count ceiling.
    source_file = source_root / "ééé.md"

    indexer = ModuleType("sfra_indexer")
    indexer.__path__ = []

    def unexpected_read(*_args, **_kwargs):
        raise AssertionError("over-budget UTF-8 path must be rejected before source read")

    indexer.read_vault_markdown_file = unexpected_read
    indexer.parse_markdown = unexpected_read
    indexer.source_address_node_ids = unexpected_read
    identity = ModuleType("sfra_indexer.identity")
    identity.deterministic_node_id = unexpected_read
    monkeypatch.setitem(sys.modules, "sfra_indexer", indexer)
    monkeypatch.setitem(sys.modules, "sfra_indexer.identity", identity)
    scan_function = _RUNNER_NAMESPACE["scan_node_id_collisions"]
    monkeypatch.setitem(scan_function.__globals__, "_MAX_SOURCE_PATH_BYTES", 8)

    with pytest.raises(PilotFailure, match="source path exceeds the configured byte limit"):
        scan_function(source_root, [source_file])


def test_find_candidate_selects_expected_heading_and_content_within_expected_path() -> None:
    find = _RUNNER_NAMESPACE["find_candidate"]
    unrelated = SimpleNamespace(
        source_path="Хогвартс/Состояние учеников.md",
        heading_path=("3. Социальные последствия",),
        raw_text="Социальные последствия испытания.",
    )
    expected = SimpleNamespace(
        source_path="Хогвартс/Состояние учеников.md",
        heading_path=("7. Что установлено и что ещё требует решения",),
        raw_text="Сохраняются ли приобретённые привычки и практические навыки.",
    )
    result = SimpleNamespace(
        batch=SimpleNamespace(candidates=[unrelated, expected])
    )

    selected, count = find(
        result,
        "Хогвартс/Состояние учеников.md",
        expected_heading="7. Что установлено и что ещё требует решения",
        expected_content_terms=("приобретённые привычки", "практические навыки"),
    )

    assert selected is expected
    assert count == 2


@pytest.mark.parametrize(
    "hidden_markup",
    [
        "<script>hidden-evidence-token</script>",
        "<style>hidden-evidence-token { display: none; }</style>",
        "<!-- hidden-evidence-token -->",
        "```text\nhidden-evidence-token\n```",
        "[visible label](https://example.test/hidden-evidence-token)",
        "Visible alpha.\n<div>Visible beta.</div>\nVisible gamma.",
    ],
    ids=("script", "style", "comment", "fenced-code", "link-destination", "block-separators"),
)
def test_find_candidate_uses_visible_semantic_projection_for_expected_terms(
    hidden_markup: str,
) -> None:
    find = _RUNNER_NAMESPACE["find_candidate"]
    candidate = SimpleNamespace(
        source_path="source/note.md",
        heading_path=("Expected heading",),
        raw_text=hidden_markup,
    )
    result = SimpleNamespace(batch=SimpleNamespace(candidates=[candidate]))

    expected_term = "hidden-evidence-token" if hidden_markup != "Visible alpha.\n<div>Visible beta.</div>\nVisible gamma." else "alphabetagamma"
    with pytest.raises(PilotFailure, match="expected path and heading and expected content not retrieved"):
        find(
            result,
            "source/note.md",
            expected_heading="Expected heading",
            expected_content_terms=(expected_term,),
        )


@pytest.mark.parametrize(
    "hidden_tag",
    [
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
    ],
)
def test_markdown_structural_inventories_ignore_hidden_raw_html(hidden_tag: str) -> None:
    heading_inventory = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullet_inventory = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = (
        "## Visible heading\n"
        + "<" + hidden_tag + ">\n"
        + "## Hidden subheading\n"
        + "- [ ] hidden task\n"
        + "</" + hidden_tag + ">\n"
        + "- [ ] visible task"
    )

    headings = heading_inventory(raw_text)
    bullets = bullet_inventory(raw_text)

    assert "Visible heading" in headings
    assert "Hidden subheading" not in headings
    assert bullets == ("- [ ] visible task",)


def test_require_expected_search_content_rejects_hidden_subheadings_and_task_bullets() -> None:
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    raw_text = (
        "Visible summary.\n"
        "<script>\n"
        "## Hidden subheading\n"
        "- [ ] hidden task\n"
        "</script>\n"
        "- [ ] visible task"
    )
    digest = _RUNNER_NAMESPACE["sha256_text"](raw_text)
    candidate = SimpleNamespace(
        node_id="selected-node",
        content_hash=digest,
        heading_path=("Expected heading",),
        raw_text=raw_text,
    )
    b1_item = {
        "node_id": "selected-node",
        "content_hash": digest,
        "heading_path": ["Expected heading"],
        "raw_text": raw_text,
    }
    w1_item = {
        "node_id": "selected-node",
        "content_hash": digest,
        "heading_path": ["Expected heading"],
        "raw_text": raw_text,
    }

    def check(**expectations):
        require(
            "hidden-structural-evidence",
            candidate,
            [b1_item],
            [w1_item],
            **expectations,
        )

    with pytest.raises(
        PilotFailure,
        match="SearchVault result omitted expected Markdown subheading Hidden subheading",
    ):
        check(expected_subheadings=("Hidden subheading",))

    with pytest.raises(
        PilotFailure,
        match="SearchVault result task bullet inventory does not match the exact expected list",
    ):
        check(expected_bullets=("- [ ] hidden task",))

    with pytest.raises(
        PilotFailure,
        match="SearchVault result expected 2 task bullets, got 1",
    ):
        check(expected_bullet_count=2)


def test_html_code_text_is_visible_semantically_but_not_as_structural_markdown() -> None:
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    heading_inventory = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullet_inventory = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = (
        "Visible summary.\n"
        "<code>hidden-as-heading: ## not a heading</code>\n"
        "<code>- [ ] not a Markdown task item</code>\n"
        "- [ ] visible task"
    )

    visible = project(raw_text).casefold()

    assert "hidden-as-heading" in visible
    assert "not a markdown task item" in visible
    assert "not a heading" in visible
    assert "not a heading" not in heading_inventory(raw_text)
    assert bullet_inventory(raw_text) == ("- [ ] visible task",)


def test_structural_inventory_preserves_visible_task_text_around_inline_hidden_html() -> None:
    raw_text = "- [ ] Visible before <script>hidden payload</script> visible after\n"

    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](raw_text) == (
        "- [ ] Visible before  visible after",
    )


@pytest.mark.parametrize(
    "hidden_prefix",
    [
        "<script>hidden payload</script>",
        '<div hidden>hidden payload</div>',
        '<span style="display:none">hidden payload</span>',
        "<dialog>hidden payload</dialog>",
    ],
)
def test_structural_inventory_does_not_promote_suffix_after_hidden_html(hidden_prefix: str) -> None:
    heading_text = hidden_prefix + "## Hidden heading\n"
    task_text = hidden_prefix + "- [ ] Hidden task\n"

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](heading_text) == set()
    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](task_text) == ()


def test_closed_details_keeps_summary_visible_and_hides_body_everywhere() -> None:
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    heading_inventory = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullet_inventory = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = (
        "Before details.\n"
        "<details>\n"
        "<summary>Visible summary token</summary>\n"
        "Hidden details body token\n"
        "## Hidden details heading\n"
        "- [ ] Hidden details task\n"
        "</details>\n"
        "## Visible heading\n"
        "- [ ] Visible task"
    )

    visible = project(raw_text).casefold()

    assert "visible summary token" in visible
    assert "hidden details body token" not in visible
    assert "hidden details heading" not in heading_inventory(raw_text)
    assert heading_inventory(raw_text) == {"Visible heading"}
    assert bullet_inventory(raw_text) == ("- [ ] Visible task",)


def test_closed_details_only_exposes_a_direct_summary_child() -> None:
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    raw_text = (
        "<details>\n"
        "<div>\n"
        "<summary>Nested summary must stay hidden</summary>\n"
        "</div>\n"
        "<summary>Direct summary remains visible</summary>\n"
        "Hidden details body token\n"
        "</details>"
    )

    visible = project(raw_text).casefold()

    assert "direct summary remains visible" in visible
    assert "nested summary must stay hidden" not in visible
    assert "hidden details body token" not in visible


def test_closed_outer_details_recovers_after_unclosed_nested_details_parent() -> None:
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    raw_text = (
        "<details>\n"
        "<div>\n"
        "<details open>\n"
        "<summary>Nested summary inherited hidden state</summary>\n"
        "Nested body remains hidden\n"
        "</div>\n"
        "<summary>Outer summary after closed parent</summary>\n"
        "Outer hidden body\n"
        "</details>"
    )

    visible = project(raw_text).casefold()

    assert "outer summary after closed parent" in visible
    assert "nested summary inherited hidden state" not in visible
    assert "nested body remains hidden" not in visible
    assert "outer hidden body" not in visible


def test_open_details_keeps_body_visible_semantically() -> None:
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    raw_text = (
        "<details open>\n"
        "<summary>Open summary token</summary>\n"
        "Open details body token\n"
        "</details>"
    )

    visible = project(raw_text).casefold()

    assert "open summary token" in visible
    assert "open details body token" in visible


def test_raw_html_block_prose_is_visible_but_not_markdown_structure() -> None:
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    heading_inventory = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullet_inventory = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = (
        "Before block.\n"
        "<div>\n"
        "## Not a Markdown heading\n"
        "- [ ] Not a Markdown task\n"
        "Visible prose inside the block.\n"
        "</div>## Not a suffix heading\n"
        "## Visible heading\n"
        "- [ ] Visible task outside"
    )

    visible = project(raw_text).casefold()
    headings = heading_inventory(raw_text)
    bullets = bullet_inventory(raw_text)

    assert "visible prose inside the block" in visible
    assert "not a markdown heading" not in headings
    assert "not a suffix heading" not in headings
    assert "- [ ] not a markdown task" not in bullets
    assert headings == {"Visible heading"}
    assert bullets == ("- [ ] Visible task outside",)


def test_find_candidate_keeps_inline_code_as_visible_text_without_parsing_its_html() -> None:
    find = _RUNNER_NAMESPACE["find_candidate"]
    raw_text = "The literal example is `<script>shown as code</script>`."
    candidate = SimpleNamespace(
        source_path="source/note.md",
        heading_path=("Expected heading",),
        raw_text=raw_text,
    )
    result = SimpleNamespace(batch=SimpleNamespace(candidates=[candidate]))

    selected, _count = find(
        result,
        "source/note.md",
        expected_heading="Expected heading",
        expected_content_terms=("shown as code",),
    )
    assert selected is candidate


def test_find_candidate_does_not_match_reference_link_identifiers_as_content() -> None:
    find = _RUNNER_NAMESPACE["find_candidate"]
    raw_text = (
        "[visible label][hidden-evidence-token]\n"
        "\n[hidden-evidence-token]: https://example.test/hidden-evidence-token"
    )
    candidate = SimpleNamespace(
        source_path="source/note.md",
        heading_path=("Expected heading",),
        raw_text=raw_text,
    )
    result = SimpleNamespace(batch=SimpleNamespace(candidates=[candidate]))

    with pytest.raises(
        PilotFailure,
        match="expected path and heading and expected content not retrieved",
    ):
        find(
            result,
            "source/note.md",
            expected_heading="Expected heading",
            expected_content_terms=("hidden-evidence-token",),
        )


def test_visible_semantic_projection_keeps_reference_label_but_not_its_identifier() -> None:
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    raw_text = (
        "[Visible reference label][hidden-reference-identifier]\n"
        "\n[hidden-reference-identifier]: https://example.test/hidden-reference-identifier"
    )

    visible = project(raw_text).casefold()

    assert "visible reference label" in visible
    assert "hidden-reference-identifier" not in visible
    assert "https://example.test" not in visible


@pytest.mark.parametrize(
    ("expected_heading", "expected_content_terms", "candidate", "expected_phase"),
    [
        (
            None,
            ("visible marker",),
            SimpleNamespace(
                source_path="other/note.md",
                heading_path=(),
                raw_text="visible marker",
            ),
            "candidate_path_missing",
        ),
        (
            "Expected heading",
            ("visible marker",),
            SimpleNamespace(
                source_path="source/note.md",
                heading_path=("Different heading",),
                raw_text="visible marker",
            ),
            "candidate_heading_missing",
        ),
        (
            "Expected heading",
            ("visible marker",),
            SimpleNamespace(
                source_path="source/note.md",
                heading_path=("Expected heading",),
                raw_text="unrelated visible body",
            ),
            "candidate_body_missing",
        ),
    ],
    ids=("path-missing", "heading-missing", "body-missing"),
)
def test_find_candidate_reports_only_fixed_failure_phase_codes(
    expected_heading,
    expected_content_terms,
    candidate,
    expected_phase,
) -> None:
    find = _RUNNER_NAMESPACE["find_candidate"]
    set_pilot_diagnostic_context("w1_case", 1)
    try:
        result = SimpleNamespace(batch=SimpleNamespace(candidates=[candidate]))
        with pytest.raises(PilotFailure):
            find(
                result,
                "source/note.md",
                expected_heading=expected_heading,
                expected_content_terms=expected_content_terms,
            )
        assert format_failure_report.__globals__["_PILOT_DIAGNOSTIC_PHASE"] == expected_phase
        report = format_failure_report(PilotFailure("private source data must not be emitted"))
        expected_report = {
            "status": "failed",
            "error_code": "PILOT_VALIDATION_FAILED",
            "stage": "w1_case",
            "case": "case-01",
            "phase": expected_phase,
        }
        if expected_phase == "candidate_body_missing":
            expected_report["candidate_counts"] = {
                "candidate_count": 1,
                "path_match_count": 1,
                "heading_match_count": 1,
                "body_match_count": 0,
                "raw_text_present_count": 1,
                "term_match_counts": [0],
            }
        assert json.loads(report) == expected_report
        assert "private source data" not in report
    finally:
        set_pilot_diagnostic_context("startup")


def test_find_candidate_rejects_same_path_when_expected_heading_is_absent() -> None:
    find = _RUNNER_NAMESPACE["find_candidate"]
    unrelated = SimpleNamespace(
        source_path="Хогвартс/Состояние учеников.md",
        heading_path=("3. Социальные последствия",),
        raw_text="Сохраняются ли приобретённые привычки.",
    )
    result = SimpleNamespace(batch=SimpleNamespace(candidates=[unrelated]))

    with pytest.raises(PilotFailure, match="expected path and heading not retrieved"):
        find(
            result,
            "Хогвартс/Состояние учеников.md",
            expected_heading="7. Что установлено и что ещё требует решения",
        )


def test_require_target_in_search_pack_binds_exact_node_id_not_only_source_path() -> None:
    require = _RUNNER_NAMESPACE["require_target_in_search_pack"]
    sibling = {
        "node_id": "sibling-node",
        "source_path": "Хогвартс/Состояние учеников.md",
    }

    with pytest.raises(PilotFailure, match="selected Node ID is not included"):
        require(
            "student-memory-case",
            "expected-node",
            "Хогвартс/Состояние учеников.md",
            [sibling],
            [sibling],
            "included",
            target_content_hash="sha256:" + "a" * 64,
        )


@pytest.mark.parametrize(
    "target_content_hash",
    [None, "sha256:not-a-digest"],
)
def test_require_target_in_search_pack_rejects_missing_or_malformed_content_digest(
    target_content_hash,
) -> None:
    require = _RUNNER_NAMESPACE["require_target_in_search_pack"]
    item = {
        "node_id": "selected-node",
        "source_path": "source/note.md",
        "content_hash": "sha256:" + "a" * 64,
    }

    with pytest.raises(PilotFailure, match="no valid content hash"):
        require(
            "invalid-content-hash",
            "selected-node",
            "source/note.md",
            [item],
            [item],
            "included",
            target_content_hash=target_content_hash,
        )


@pytest.mark.parametrize(
    "mismatch_layer",
    ["B1 Context Pack", "W1 search projection"],
)
def test_require_target_in_search_pack_rejects_stale_b1_or_w1_content_digest(
    mismatch_layer: str,
) -> None:
    require = _RUNNER_NAMESPACE["require_target_in_search_pack"]
    expected_hash = "sha256:" + "a" * 64
    stale_hash = "sha256:" + "b" * 64
    b1_item = {
        "node_id": "selected-node",
        "source_path": "source/note.md",
        "content_hash": stale_hash if mismatch_layer == "B1 Context Pack" else expected_hash,
    }
    w1_item = {
        "node_id": "selected-node",
        "source_path": "source/note.md",
        "content_hash": stale_hash if mismatch_layer == "W1 search projection" else expected_hash,
    }

    with pytest.raises(PilotFailure) as error:
        require(
            "stale-content-hash",
            "selected-node",
            "source/note.md",
            [b1_item],
            [w1_item],
            "included",
            target_content_hash=expected_hash,
        )

    assert "mismatched content hash in " + mismatch_layer in str(error.value)


def test_require_expected_search_content_verifies_same_node_in_e2_b1_and_w1() -> None:
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    heading = "7. Открытые вопросы и направления дальнейшей работы"
    raw_text = (
        "#### 7.1. Alpha\n- first task\n"
        "#### 7.2. Beta\n- second task\n"
    )
    candidate = SimpleNamespace(
        node_id="register-node",
        content_hash=_RUNNER_NAMESPACE["sha256_text"](raw_text),
        heading_path=(heading,),
        raw_text=raw_text,
    )
    included = [{
        "node_id": "register-node",
        "source_path": "Хоггвартс/Устройство Хогвартса.md",
        "content_hash": _RUNNER_NAMESPACE["sha256_text"](raw_text),
        "heading_path": [heading],
        "raw_text": raw_text,
    }]
    projected = [{
        "node_id": "register-node",
        "source_path": "Хоггвартс/Устройство Хогвартса.md",
        "content_hash": _RUNNER_NAMESPACE["sha256_text"](raw_text),
        "heading_path": [heading],
        "raw_text": raw_text,
    }]

    result = require(
        "synthetic-register",
        candidate,
        included,
        projected,
        expected_heading=heading,
        expected_bullet_count=2,
        expected_subheadings=("7.1. Alpha", "7.2. Beta"),
        expected_content_terms=("first task", "second task"),
        expected_bullets=("- first task", "- second task"),
    )

    assert result == {
        "heading_depth": 1,
        "task_bullet_count": 2,
        "required_subheading_count": 2,
        "exact_task_bullets_verified": True,
        "verified_content_term_count": 2,
    }
    emitted_summary = repr(result)
    for source_value in (
        heading,
        "7.1. Alpha",
        "7.2. Beta",
        "first task",
        "second task",
    ):
        assert source_value not in emitted_summary


@pytest.mark.parametrize(
    "mismatch_layer",
    ["B1 Context Pack", "W1 search projection"],
)
def test_require_expected_search_content_rejects_stale_content_hash_binding(
    mismatch_layer: str,
) -> None:
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    expected_hash = _RUNNER_NAMESPACE["sha256_text"]("Expected semantic content.")
    stale_hash = "sha256:" + "b" * 64
    candidate = SimpleNamespace(
        node_id="selected-node",
        content_hash=expected_hash,
        heading_path=("Expected heading",),
        raw_text="Expected semantic content.",
    )
    b1_item = {
        "node_id": "selected-node",
        "content_hash": stale_hash if mismatch_layer == "B1 Context Pack" else expected_hash,
        "heading_path": ["Expected heading"],
        "raw_text": "Expected semantic content.",
    }
    w1_item = {
        "node_id": "selected-node",
        "content_hash": stale_hash if mismatch_layer == "W1 search projection" else expected_hash,
        "heading_path": ["Expected heading"],
        "raw_text": "Expected semantic content.",
    }

    with pytest.raises(PilotFailure) as error:
        require(
            "stale-content-hash",
            candidate,
            [b1_item],
            [w1_item],
            expected_heading="Expected heading",
            expected_content_terms=("Expected semantic content",),
        )

    assert mismatch_layer + " content hash does not match the SearchVault candidate" in str(error.value)


@pytest.mark.parametrize(
    "mismatch_layer",
    ["SearchVault result", "B1 Context Pack", "W1 search projection"],
)
def test_require_expected_search_content_rejects_text_tampering_with_stale_digest(
    mismatch_layer: str,
) -> None:
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    expected_text = "Expected semantic content."
    tampered_text = "Tampered semantic content."
    expected_hash = _RUNNER_NAMESPACE["sha256_text"](expected_text)
    candidate_text = tampered_text if mismatch_layer == "SearchVault result" else expected_text
    candidate = SimpleNamespace(
        node_id="selected-node",
        content_hash=expected_hash,
        heading_path=("Expected heading",),
        raw_text=candidate_text,
    )
    b1_text = tampered_text if mismatch_layer == "B1 Context Pack" else expected_text
    w1_text = tampered_text if mismatch_layer == "W1 search projection" else expected_text
    included = [{
        "node_id": "selected-node",
        "content_hash": expected_hash,
        "heading_path": ["Expected heading"],
        "raw_text": b1_text,
    }]
    projected = [{
        "node_id": "selected-node",
        "content_hash": expected_hash,
        "heading_path": ["Expected heading"],
        "raw_text": w1_text,
    }]

    with pytest.raises(PilotFailure) as error:
        require(
            "tampered-projection",
            candidate,
            included,
            projected,
            expected_heading="Expected heading",
            expected_content_terms=("Expected semantic content",),
        )

    if mismatch_layer == "SearchVault result":
        assert "SearchVault result text does not match its content hash" in str(error.value)
    else:
        assert mismatch_layer + " raw text does not match its content hash" in str(error.value)


@pytest.mark.parametrize(
    "missing_layer",
    ["SearchVault result", "B1 Context Pack", "W1 search projection"],
)
def test_markdown_scanner_requires_actual_markdown_subheadings(
    missing_layer: str,
) -> None:
    actual_heading = "#### 7.1. Alpha\n- first task\n"
    prose_mention = "The text mentions 7.1. Alpha, but it is not a heading.\n- first task\n"
    texts = {
        "SearchVault result": prose_mention if missing_layer == "SearchVault result" else actual_heading,
        "B1 Context Pack": prose_mention if missing_layer == "B1 Context Pack" else actual_heading,
        "W1 search projection": prose_mention if missing_layer == "W1 search projection" else actual_heading,
    }
    headings = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    for layer, raw_text in texts.items():
        assert ("7.1. Alpha" in headings(raw_text)) is (layer != missing_layer)


@pytest.mark.parametrize(
    "mismatch_layer",
    ["SearchVault result", "B1 Context Pack", "W1 search projection"],
)
def test_markdown_scanner_rejects_replaced_task_bullet_even_when_count_matches(
    mismatch_layer: str,
) -> None:
    complete_text = "#### 7.1. Alpha\n- first task\n- second task\n"
    replaced_text = "#### 7.1. Alpha\n- first task\n- unrelated replacement\n"
    texts = {
        "SearchVault result": replaced_text if mismatch_layer == "SearchVault result" else complete_text,
        "B1 Context Pack": replaced_text if mismatch_layer == "B1 Context Pack" else complete_text,
        "W1 search projection": replaced_text if mismatch_layer == "W1 search projection" else complete_text,
    }
    bullets = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    for layer, raw_text in texts.items():
        inventory = bullets(raw_text)
        if layer == mismatch_layer:
            assert len(inventory) == 2
            assert inventory != ("- first task", "- second task")
        else:
            assert inventory == ("- first task", "- second task")


def test_require_expected_search_content_rejects_truncated_w1_task_register() -> None:
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    heading = "7. Открытые вопросы и направления дальнейшей работы"
    full_text = "#### 7.1. Alpha\n- first task\n#### 7.2. Beta\n- second task\n"
    candidate = SimpleNamespace(
        node_id="register-node",
        content_hash=_RUNNER_NAMESPACE["sha256_text"](full_text),
        heading_path=(heading,),
        raw_text=full_text,
    )
    included = [{
        "node_id": "register-node",
        "content_hash": _RUNNER_NAMESPACE["sha256_text"](full_text),
        "heading_path": [heading],
        "raw_text": full_text,
    }]
    projected = [{
        "node_id": "register-node",
        "content_hash": _RUNNER_NAMESPACE["sha256_text"](full_text),
        "heading_path": [heading],
        "raw_text": "#### 7.1. Alpha\n- first task\n",
    }]

    with pytest.raises(PilotFailure, match="W1 search projection raw text does not match its content hash"):
        require(
            "synthetic-register",
            candidate,
            included,
            projected,
            expected_heading=heading,
            expected_bullet_count=2,
            expected_subheadings=("7.1. Alpha", "7.2. Beta"),
        )


def test_require_expected_search_content_rejects_semantic_content_in_sibling_node() -> None:
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    heading = "7. Что установлено и что ещё требует решения"
    source_text = (
        "Сохраняются ли приобретённые привычки и практические навыки; "
        "какой объём учебных знаний остаётся доступен; "
        "нормально ли запоминаются события после пробуждения."
    )
    candidate = SimpleNamespace(
        node_id="student-memory-node",
        content_hash=_RUNNER_NAMESPACE["sha256_text"](source_text),
        heading_path=(heading,),
        raw_text=source_text,
    )
    sibling_text = "Приобретённые привычки и практические навыки обсуждаются в другой части."
    included = [{
        "node_id": "student-memory-node",
        "content_hash": _RUNNER_NAMESPACE["sha256_text"](source_text),
        "heading_path": [heading],
        "raw_text": source_text,
    }]
    projected = [{
        "node_id": "sibling-node",
        "content_hash": _RUNNER_NAMESPACE["sha256_text"](sibling_text),
        "heading_path": [heading],
        "raw_text": sibling_text,
    }]

    with pytest.raises(PilotFailure, match="exact selected Node ID is missing from B1 or W1"):
        require(
            "student-memory-case",
            candidate,
            included,
            projected,
            expected_heading=heading,
            expected_content_terms=("приобретённые привычки", "после пробуждения"),
        )


def test_require_expected_search_content_requires_semantic_terms_in_b1_and_w1() -> None:
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    heading = "7. Что установлено и что ещё требует решения"
    source_text = "Приобретённые привычки и практические навыки после пробуждения."
    candidate = SimpleNamespace(
        node_id="student-memory-node",
        content_hash=_RUNNER_NAMESPACE["sha256_text"](source_text),
        heading_path=(heading,),
        raw_text=source_text,
    )
    included = [{
        "node_id": "student-memory-node",
        "content_hash": _RUNNER_NAMESPACE["sha256_text"]("Unrelated content without expected terms."),
        "heading_path": [heading],
        "raw_text": "Unrelated content without expected terms.",
    }]
    projected = [{
        "node_id": "student-memory-node",
        "content_hash": _RUNNER_NAMESPACE["sha256_text"](source_text),
        "heading_path": [heading],
        "raw_text": source_text,
    }]

    with pytest.raises(
        PilotFailure,
        match="B1 Context Pack content hash does not match the SearchVault candidate",
    ):
        require(
            "student-memory-case",
            candidate,
            included,
            projected,
            expected_heading=heading,
            expected_content_terms=("приобретённые привычки",),
        )




@pytest.mark.parametrize(
    "hidden_markdown",
    [
        "Visible source summary.\n\x60\x60\x60text\nhidden-evidence-token\n\x60\x60\x60\n",
        "Visible source summary. <!-- hidden-evidence-token -->",
        "Visible source summary.\n<!--\nhidden-evidence-token\n-->\n",
        "# hidden-evidence-token",
        "hidden-evidence-token\n====================",
    ],
    ids=(
        "fenced-code", "inline-html-comment", "multiline-html-comment",
        "atx-heading", "setext-heading",
    ),
)
def test_require_expected_search_content_rejects_terms_hidden_from_visible_markdown(
    hidden_markdown: str,
) -> None:
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    digest = _RUNNER_NAMESPACE["sha256_text"](hidden_markdown)
    candidate = SimpleNamespace(
        node_id="selected-node",
        content_hash=digest,
        heading_path=("Expected heading",),
        raw_text=hidden_markdown,
    )
    b1_item = {
        "node_id": "selected-node",
        "content_hash": digest,
        "heading_path": ["Expected heading"],
        "raw_text": hidden_markdown,
    }
    w1_item = {
        "node_id": "selected-node",
        "content_hash": digest,
        "heading_path": ["Expected heading"],
        "raw_text": hidden_markdown,
    }

    with pytest.raises(
        PilotFailure,
        match="SearchVault result omitted expected visible body content term hidden-evidence-token",
    ):
        require(
            "hidden-semantic-evidence",
            candidate,
            [b1_item],
            [w1_item],
            expected_heading="Expected heading",
            expected_content_terms=("hidden-evidence-token",),
        )


@pytest.mark.parametrize(
    "hidden_markup",
    [
        "<script>hidden-evidence-token</script>",
        "<style>hidden-evidence-token { display: none; }</style>",
        "<template>hidden-evidence-token</template>",
        "<head><title>hidden-evidence-token</title></head>",
        "<pre><code>hidden-evidence-token</code></pre>",
        "<iframe>hidden-evidence-token</iframe>",
        "<noscript>hidden-evidence-token</noscript>",
        "<div hidden>hidden-evidence-token</div>",
        '<span hidden="">hidden-evidence-token</span>',
        '<span style="display: none">hidden-evidence-token</span>',
        '<span style="display:none !important">hidden-evidence-token</span>',
        '<div style="visibility: hidden">hidden-evidence-token</div>',
        '<div style="visibility:collapse">hidden-evidence-token</div>',
        '<div style="content-visibility: hidden">hidden-evidence-token</div>',
        "<dialog>hidden-evidence-token</dialog>",
        "<h1>hidden-evidence-token</h1>",
        "<h2><strong>hidden-evidence-token</strong></h2>",
    ],
    ids=(
        "script", "style", "template", "head-title", "pre-code", "iframe",
        "noscript", "hidden-attribute", "empty-hidden-attribute", "display-none",
        "display-none-important", "visibility-hidden", "visibility-collapse",
        "content-visibility-hidden", "closed-dialog", "html-h1", "html-h2-nested",
    ),
)
def test_require_expected_search_content_rejects_terms_hidden_in_raw_html_blocks(
    hidden_markup: str,
) -> None:
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    raw_text = "Visible summary before.\n" + hidden_markup + "\nVisible summary after."
    digest = _RUNNER_NAMESPACE["sha256_text"](raw_text)
    candidate = SimpleNamespace(
        node_id="selected-node",
        content_hash=digest,
        heading_path=("Expected heading",),
        raw_text=raw_text,
    )
    b1_item = {
        "node_id": "selected-node",
        "content_hash": digest,
        "heading_path": ["Expected heading"],
        "raw_text": raw_text,
    }
    w1_item = {
        "node_id": "selected-node",
        "content_hash": digest,
        "heading_path": ["Expected heading"],
        "raw_text": raw_text,
    }

    with pytest.raises(
        PilotFailure,
        match="SearchVault result omitted expected visible body content term hidden-evidence-token",
    ):
        require(
            "hidden-raw-html-evidence",
            candidate,
            [b1_item],
            [w1_item],
            expected_heading="Expected heading",
            expected_content_terms=("hidden-evidence-token",),
        )


def test_visible_semantic_projection_keeps_prose_around_hidden_html_blocks() -> None:
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    raw_text = (
        "Visible alpha.\n"
        "<script>hidden-script-token</script>\n"
        "Visible beta.\n"
        "<style>hidden-style-token { color: red; }</style>\n"
        "Visible gamma."
    )

    visible = project(raw_text).casefold()

    assert "visible alpha." in visible
    assert "visible beta." in visible
    assert "visible gamma." in visible
    assert "hidden-script-token" not in visible
    assert "hidden-style-token" not in visible


@pytest.mark.parametrize(
    "missing_layer",
    ["SearchVault result", "B1 Context Pack", "W1 search projection"],
)
def test_require_expected_search_content_rejects_missing_content_digests(missing_layer: str) -> None:
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    raw_text = "Expected verified content."
    digest = _RUNNER_NAMESPACE["sha256_text"](raw_text)
    candidate = SimpleNamespace(
        node_id="selected-node",
        heading_path=("Expected heading",),
        raw_text=raw_text,
    )
    b1_item = {"node_id": "selected-node", "heading_path": ["Expected heading"], "raw_text": raw_text}
    w1_item = {"node_id": "selected-node", "heading_path": ["Expected heading"], "raw_text": raw_text}
    if missing_layer != "SearchVault result":
        candidate.content_hash = digest
    if missing_layer != "B1 Context Pack":
        b1_item["content_hash"] = digest
    if missing_layer != "W1 search projection":
        w1_item["content_hash"] = digest

    with pytest.raises(PilotFailure) as error:
        require(
            "missing-content-digest",
            candidate,
            [b1_item],
            [w1_item],
            expected_heading="Expected heading",
        )

    if missing_layer == "SearchVault result":
        assert "SearchVault candidate has no canonical content hash" in str(error.value)
    else:
        assert missing_layer + " content hash does not match the SearchVault candidate" in str(error.value)


def test_build_search_vault_payload_preserves_typed_filters_and_budget() -> None:
    build_payload = _RUNNER_NAMESPACE["build_search_vault_payload"]
    excluded_paths = [
        "Хоггвартс/Устройство Хогвартса.md",
        "разобрать/Не использовать.md",
    ]
    markers = ["- [ ] ", "- [x] ", "TODO:", "FIXME:"]
    spec = {
        "label": "structured-marker-test",
        "query": "Search prose does not encode structured filters",
        "search_budget_tokens": 4500,
        "excluded_paths": excluded_paths,
        "literal_line_markers": markers,
    }

    payload = build_payload(spec)

    assert payload["query"] == spec["query"]
    assert payload["excluded_paths"] == excluded_paths
    assert payload["literal_line_markers"] == markers
    assert payload["budget_tokens"] == 4500
    assert "excluded_paths" not in payload["query"]
    assert "literal_line_markers" not in payload["query"]


def test_structured_search_filter_projection_accepts_only_allowed_marker_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from types import ModuleType, SimpleNamespace

    package = ModuleType("sfra_context_builder")
    package.__path__ = []
    validation = ModuleType("sfra_context_builder.validation")
    validation.has_literal_task_marker = lambda raw_text, markers: any(
        line.startswith(marker)
        for line in raw_text.splitlines()
        for marker in markers
    )
    monkeypatch.setitem(sys.modules, "sfra_context_builder", package)
    monkeypatch.setitem(sys.modules, "sfra_context_builder.validation", validation)

    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    excluded = ("Хоггвартс/Устройство Хогвартса.md",)
    markers = ("- [ ] ", "- [x] ", "TODO:")
    items = [
        SimpleNamespace(
            source_path="Проекты/Задачи.md",
            raw_text="## План\n- [ ] Первая задача\n",
        ),
        {
            "source_path": "Работа/Очередь.md",
            "raw_text": "TODO: проверить интеграцию\n",
        },
    ]

    assert verify(
        "synthetic",
        items,
        excluded_paths=excluded,
        literal_line_markers=markers,
    ) == 2
    assert verify(
        "empty",
        [],
        excluded_paths=excluded,
        literal_line_markers=markers,
    ) == 0


@pytest.mark.parametrize(
    ("filter_kwargs", "expected"),
    [
        (
            {"excluded_paths": ("../outside.md",), "check_markers": False},
            "excluded paths must contain canonical source paths",
        ),
        (
            {"excluded_paths": ("C:/outside.md",), "check_markers": False},
            "excluded paths must contain canonical source paths",
        ),
        (
            {"excluded_paths": (123,), "check_markers": False},
            "excluded paths must contain canonical source paths",
        ),
        (
            {"literal_line_markers": ("",)},
            "literal task markers must be a list of non-empty strings",
        ),
        (
            {"literal_line_markers": (123,)},
            "literal task markers must be a list of non-empty strings",
        ),
        (
            {"literal_line_markers": ("TODO:",), "check_markers": "false"},
            "task-marker validation flag must be a boolean",
        ),
    ],
)
def test_structured_search_filter_projection_preflights_filter_inputs_even_for_empty_results(
    filter_kwargs,
    expected: str,
) -> None:
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]

    # Empty retrieval output must not turn malformed exclusions or markers
    # into a vacuous pass. These inputs are validated before iterating results.
    with pytest.raises(PilotFailure, match=expected):
        verify("empty-filter-regression", [], **filter_kwargs)


@pytest.mark.parametrize(
    ("items", "excluded_paths", "markers", "expected"),
    [
        (
            [{"source_path": "Хоггвартс/Устройство Хогвартса.md", "raw_text": "- [ ] task"}],
            ("Хоггвартс/Устройство Хогвартса.md",),
            ("- [ ] ",),
            "explicitly excluded path",
        ),
        (
            [{"source_path": "Проекты/Задачи.md", "raw_text": "- обычный пункт"}],
            (),
            ("- [ ] ", "TODO:"),
            "does not contain any requested literal task marker",
        ),
        (
            [{"source_path": "../outside.md", "raw_text": "- [ ] task"}],
            (),
            ("- [ ] ",),
            "no canonical source path",
        ),
        (
            [{"source_path": "C:/outside.md", "raw_text": "- [ ] task"}],
            (),
            ("- [ ] ",),
            "no canonical source path",
        ),
        (
            [{"source_path": "folder/\x7foutside.md", "raw_text": "- [ ] task"}],
            (),
            ("- [ ] ",),
            "no canonical source path",
        ),
    ],
)
def test_structured_search_filter_projection_rejects_false_positives(
    monkeypatch: pytest.MonkeyPatch,
    items,
    excluded_paths,
    markers,
    expected,
) -> None:
    import sys
    from types import ModuleType

    package = ModuleType("sfra_context_builder")
    package.__path__ = []
    validation = ModuleType("sfra_context_builder.validation")
    validation.has_literal_task_marker = lambda raw_text, allowed: any(
        line.startswith(marker)
        for line in raw_text.splitlines()
        for marker in allowed
    )
    monkeypatch.setitem(sys.modules, "sfra_context_builder", package)
    monkeypatch.setitem(sys.modules, "sfra_context_builder.validation", validation)

    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    with pytest.raises(PilotFailure, match=expected):
        verify(
            "synthetic",
            items,
            excluded_paths=excluded_paths,
            literal_line_markers=markers,
        )


@pytest.mark.parametrize(
    "mismatch_layer",
    ["SearchVault result", "B1 Context Pack", "W1 search projection"],
)
def test_markdown_heading_scanner_ignores_fenced_code_on_each_surface(
    mismatch_layer: str,
) -> None:
    complete_text = "#### 7.1. Alpha\n"
    fenced_text = "~~~markdown\n#### 7.1. Alpha\n~~~ \t\n"
    texts = {
        "SearchVault result": fenced_text if mismatch_layer == "SearchVault result" else complete_text,
        "B1 Context Pack": fenced_text if mismatch_layer == "B1 Context Pack" else complete_text,
        "W1 search projection": fenced_text if mismatch_layer == "W1 search projection" else complete_text,
    }
    headings = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    for layer, raw_text in texts.items():
        assert ("7.1. Alpha" in headings(raw_text)) is (layer != mismatch_layer)


@pytest.mark.parametrize(
    "mismatch_layer",
    ["SearchVault result", "B1 Context Pack", "W1 search projection"],
)
def test_markdown_bullet_scanner_ignores_fenced_code_on_each_surface(
    mismatch_layer: str,
) -> None:
    complete_text = "#### 7.1. Alpha\n- first task\n- second task\n"
    fenced_text = "#### 7.1. Alpha\n~~~markdown\n- first task\n- second task\n~~~\n"
    texts = {
        "SearchVault result": fenced_text if mismatch_layer == "SearchVault result" else complete_text,
        "B1 Context Pack": fenced_text if mismatch_layer == "B1 Context Pack" else complete_text,
        "W1 search projection": fenced_text if mismatch_layer == "W1 search projection" else complete_text,
    }
    bullets = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    for layer, raw_text in texts.items():
        inventory = bullets(raw_text)
        if layer == mismatch_layer:
            assert inventory == ()
        else:
            assert inventory == ("- first task", "- second task")


def test_required_context_is_exempt_from_task_markers_but_not_path_exclusions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from types import ModuleType

    package = ModuleType("sfra_context_builder")
    package.__path__ = []
    validation = ModuleType("sfra_context_builder.validation")
    validation.has_literal_task_marker = lambda raw_text, markers: any(
        line.startswith(marker)
        for line in raw_text.splitlines()
        for marker in markers
    )
    monkeypatch.setitem(sys.modules, "sfra_context_builder", package)
    monkeypatch.setitem(sys.modules, "sfra_context_builder.validation", validation)

    included = [
        {
            "node_id": "retrieval-node",
            "source_path": "Проекты/Задачи.md",
            "inclusion_reason": "retrieval_candidate",
            "raw_text": "- [ ] Выполнить задачу",
        },
        {
            "node_id": "parent-node",
            "source_path": "Проекты/Контекст.md",
            "inclusion_reason": "required_parent_context",
            "raw_text": "## Родительский контекст без task-маркера",
        },
    ]
    retrieval_items = _RUNNER_NAMESPACE[
        "_retrieval_candidate_projection_items"
    ](included)
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    markers = ("- [ ] ", "TODO:")

    assert len(retrieval_items) == 1
    assert retrieval_items[0]["node_id"] == "retrieval-node"
    assert verify(
        "all included paths",
        included,
        check_markers=False,
    ) == 2
    assert verify(
        "retrieval marker filter",
        retrieval_items,
        literal_line_markers=markers,
    ) == 1

    with pytest.raises(PilotFailure, match="explicitly excluded path"):
        verify(
            "dependency path exclusion",
            included,
            excluded_paths=("Проекты/Контекст.md",),
            check_markers=False,
        )



def test_retrieval_candidate_projection_rejects_unknown_inclusion_reason() -> None:
    project = _RUNNER_NAMESPACE["_retrieval_candidate_projection_items"]
    for inclusion_reason in ("unknown", None, [], "required_parent"):
        with pytest.raises(PilotFailure, match="unsupported inclusion reason"):
            project(
                [{
                    "node_id": "untrusted-node",
                    "source_path": "Projects/Other.md",
                    "inclusion_reason": inclusion_reason,
                    "raw_text": "No task marker",
                }]
            )


def test_retrieval_candidate_projection_keeps_only_validated_context_reasons() -> None:
    project = _RUNNER_NAMESPACE["_retrieval_candidate_projection_items"]
    items = [
        {"node_id": "retrieval", "inclusion_reason": "retrieval_candidate"},
        {"node_id": "dependency", "inclusion_reason": "required_dependency"},
        {"node_id": "parent", "inclusion_reason": "required_parent_context"},
    ]

    assert [item["node_id"] for item in project(items)] == ["retrieval"]


def test_prior_unfiltered_exclusion_requires_visibility_on_search_b1_and_w1() -> None:
    require = _RUNNER_NAMESPACE["require_prior_unfiltered_hit"]
    target = "Хоггвартс/Устройство Хогвартса.md"
    identity = (target, "node_" + "a" * 64, "sha256:" + "b" * 64)
    observations = {
        "hogwarts-profile-and-faculties": {
            "query": "магический профиль ученика факультетская система распределяющая шляпа",
            "candidate_paths": (target, "other.md"),
            "b1_paths": ("other.md", target),
            "w1_paths": (target,),
            "candidate_content_identities": (identity,),
            "b1_content_identities": (identity,),
            "w1_content_identities": (identity,),
            "w1_content_status": "included",
        }
    }

    assert require(
        "structured-exact-source-exclusion",
        "магический профиль ученика факультетская система распределяющая шляпа",
        (target,),
        "hogwarts-profile-and-faculties",
        observations,
    ) == target


@pytest.mark.parametrize(
    "missing_surface",
    ["candidate_content_identities", "b1_content_identities", "w1_content_identities"],
)
def test_prior_unfiltered_exclusion_rejects_vacuous_visibility_on_any_surface(
    missing_surface: str,
) -> None:
    require = _RUNNER_NAMESPACE["require_prior_unfiltered_hit"]
    target = "Хоггвартс/Устройство Хогвартса.md"
    identity = (target, "node_" + "a" * 64, "sha256:" + "b" * 64)
    observations = {
        "unfiltered": {
            "query": "same query",
            "candidate_paths": (target,),
            "b1_paths": (target,),
            "w1_paths": (target,),
            "candidate_content_identities": (identity,),
            "b1_content_identities": (identity,),
            "w1_content_identities": (identity,),
            "w1_content_status": "included",
        }
    }
    observations["unfiltered"][missing_surface] = ()

    with pytest.raises(PilotFailure, match="not previously visible with identical verified content in Search, B1 and W1"):
        require("filtered", "same query", (target,), "unfiltered", observations)


def test_prior_unfiltered_exclusion_requires_same_query_and_included_w1_content() -> None:
    require = _RUNNER_NAMESPACE["require_prior_unfiltered_hit"]
    target = "Хоггвартс/Устройство Хогвартса.md"
    identity = (target, "node_" + "a" * 64, "sha256:" + "b" * 64)
    observations = {
        "unfiltered": {
            "query": "same query",
            "candidate_paths": (target,),
            "b1_paths": (target,),
            "w1_paths": (target,),
            "candidate_content_identities": (identity,),
            "b1_content_identities": (identity,),
            "w1_content_identities": (identity,),
            "w1_content_status": "omitted_too_large",
        }
    }

    with pytest.raises(PilotFailure, match="query does not match"):
        require("filtered", "different query", (target,), "unfiltered", observations)
    with pytest.raises(PilotFailure, match="not previously visible with identical verified content in Search, B1 and W1"):
        require("filtered", "same query", (target,), "unfiltered", observations)


def test_prior_unfiltered_exclusion_rejects_same_path_with_different_node_identity() -> None:
    require = _RUNNER_NAMESPACE["require_prior_unfiltered_hit"]
    target = "Хоггвартс/Устройство Хогвартса.md"
    candidate_identity = (target, "node_" + "a" * 64, "sha256:" + "b" * 64)
    mismatched_w1_identity = (target, "node_" + "c" * 64, "sha256:" + "d" * 64)
    observations = {
        "unfiltered": {
            "query": "same query",
            "candidate_content_identities": (candidate_identity,),
            "b1_content_identities": (candidate_identity,),
            "w1_content_identities": (mismatched_w1_identity,),
            "w1_content_status": "included",
        }
    }

    with pytest.raises(PilotFailure, match="not previously visible with identical verified content"):
        require("filtered", "same query", (target,), "unfiltered", observations)


def test_prior_task_marker_filter_requires_same_unfiltered_node_to_disappear() -> None:
    require = _RUNNER_NAMESPACE["require_prior_unfiltered_non_task_hit"]
    target = "персонажи/ученики/Гарри Поттер.md"
    raw_text = "Harry profile with ordinary hyphen bullets.\n- ordinary list item\n"
    digest = _RUNNER_NAMESPACE["sha256_text"](raw_text)
    identity = (target, "node_" + "a" * 64, digest)
    observations = {
        "harry-profile": {
            "query": "Harry leadership query",
            "selected_content_identity": identity,
            "selected_content_has_task_marker": False,
            "selected_content_visible_as_retrieval_candidate_on_all_surfaces": True,
            "w1_content_status": "included",
        }
    }

    assert require(
        "task-marker-filter",
        "Harry leadership query",
        ("excluded.md",),
        "harry-profile",
        observations,
        [],
        [],
        [],
    ) == target


@pytest.mark.parametrize("remaining_surface", ["SearchVault", "B1", "W1"])
def test_prior_task_marker_filter_rejects_same_node_remaining_in_any_retrieval_surface(
    remaining_surface: str,
) -> None:
    require = _RUNNER_NAMESPACE["require_prior_unfiltered_non_task_hit"]
    target = "персонажи/ученики/Гарри Поттер.md"
    raw_text = "Harry profile without task markers"
    digest = _RUNNER_NAMESPACE["sha256_text"](raw_text)
    identity = (target, "node_" + "a" * 64, digest)
    observations = {
        "harry-profile": {
            "query": "same query",
            "selected_content_identity": identity,
            "selected_content_has_task_marker": False,
            "selected_content_visible_as_retrieval_candidate_on_all_surfaces": True,
            "w1_content_status": "included",
        }
    }
    retained_item = {
        "source_path": target,
        "node_id": identity[1],
        "content_hash": digest,
        "raw_text": raw_text,
    }
    surfaces = {"SearchVault": [], "B1": [], "W1": []}
    surfaces[remaining_surface] = [retained_item]

    with pytest.raises(
        PilotFailure,
        match="filter retained the prior non-task Node ID in " + remaining_surface,
    ):
        require(
            "task-marker-filter",
            "same query",
            (),
            "harry-profile",
            observations,
            surfaces["SearchVault"],
            surfaces["B1"],
            surfaces["W1"],
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("selected_content_has_task_marker", True),
        ("selected_content_visible_as_retrieval_candidate_on_all_surfaces", False),
        ("w1_content_status", "omitted_too_large"),
    ],
)
def test_prior_task_marker_filter_rejects_unproven_prior_content(field: str, value: object) -> None:
    require = _RUNNER_NAMESPACE["require_prior_unfiltered_non_task_hit"]
    identity = ("profile.md", "node_" + "a" * 64, "sha256:" + "b" * 64)
    prior = {
        "query": "same query",
        "selected_content_identity": identity,
        "selected_content_has_task_marker": False,
        "selected_content_visible_as_retrieval_candidate_on_all_surfaces": True,
        "w1_content_status": "included",
    }
    prior[field] = value
    observations = {"prior": prior}

    with pytest.raises(PilotFailure, match="not proven|not included|not a retrieval candidate"):
        require("filtered", "same query", (), "prior", observations, [], [], [])


def test_prior_task_marker_filter_rejects_node_also_removed_by_path_exclusion() -> None:
    require = _RUNNER_NAMESPACE["require_prior_unfiltered_non_task_hit"]
    target = "profile.md"
    identity = (target, "node_" + "a" * 64, "sha256:" + "b" * 64)
    observations = {
        "prior": {
            "query": "same query",
            "selected_content_identity": identity,
            "selected_content_has_task_marker": False,
            "selected_content_visible_as_retrieval_candidate_on_all_surfaces": True,
            "w1_content_status": "included",
        }
    }

    with pytest.raises(PilotFailure, match="also excluded by source path"):
        require("filtered", "same query", (target,), "prior", observations, [], [], [])


def test_verified_content_identity_requires_raw_text_to_match_digest() -> None:
    verified = _RUNNER_NAMESPACE["_verified_content_identities"]
    target = "Хоггвартс/Устройство Хогвартса.md"
    raw_text = "verified source text"
    digest = _RUNNER_NAMESPACE["sha256_text"](raw_text)
    valid = {
        "source_path": target,
        "node_id": "node_" + "a" * 64,
        "content_hash": digest,
        "raw_text": raw_text,
    }
    stale = dict(valid, raw_text="different text")

    assert verified([valid]) == ((target, valid["node_id"], digest),)
    assert verified([stale]) == ()


def test_selected_node_projection_rejects_mismatched_content_hash() -> None:
    require = _RUNNER_NAMESPACE["require_target_in_search_pack"]
    selected = {
        "node_id": "selected-node",
        "source_path": "Хогвартс/Состояние учеников.md",
        "content_hash": "sha256:" + "a" * 64,
    }
    stale = dict(selected, content_hash="sha256:" + "b" * 64)

    with pytest.raises(PilotFailure, match="mismatched content hash"):
        require(
            "student-memory-case",
            "selected-node",
            "Хогвартс/Состояние учеников.md",
            [stale],
            [selected],
            "included",
            target_content_hash="sha256:" + "a" * 64,
        )


def test_b1_deferred_paths_are_subject_to_exact_source_exclusions() -> None:
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    excluded = "Хогвартс/Устройство Хогвартса.md"
    deferred = [{
        "node_id": "deferred-node",
        "source_path": excluded,
        "reason": "budget_limit",
    }]

    with pytest.raises(PilotFailure, match="explicitly excluded path"):
        verify(
            "B1 Deferred",
            deferred,
            excluded_paths=(excluded,),
            check_markers=False,
        )


@pytest.mark.parametrize(
    "path",
    ["folder/" + chr(127) + "note.md", "folder/" + chr(31) + "note.md"],
)
def test_structured_filter_projection_rejects_ascii_control_path_characters(path: str) -> None:
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    with pytest.raises(PilotFailure, match="canonical source path"):
        verify(
            "control-path",
            [{"source_path": path, "raw_text": "- [ ] task"}],
            literal_line_markers=("- [ ] ",),
        )



@pytest.mark.parametrize(
    "path",
    [
        "folder/" + chr(0x80) + "note.md",
        "folder/" + chr(0x85) + "note.md",
        "folder/" + chr(0x9F) + "note.md",
        "x" * 4097,
        "é" * 2049,
        "folder/" + chr(0xD800) + "note.md",
    ],
)
def test_structured_filter_projection_rejects_c1_controls_and_unencodable_or_oversized_paths(
    path: str,
) -> None:
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    with pytest.raises(PilotFailure, match="canonical source path"):
        verify(
            "invalid-path",
            [{"source_path": path, "raw_text": "- [ ] task"}],
            literal_line_markers=("- [ ] ",),
        )


@pytest.mark.parametrize(
    "separator",
    [chr(0x2028), chr(0x2029), chr(0x85), chr(0x0B), chr(0x0C)],

)
def test_markdown_heading_and_bullet_scanners_reject_non_markdown_line_separators(
    separator: str,
) -> None:
    raw_text = (
        "ordinary paragraph"
        + separator
        + "#### 7.1. Fake heading"
        + separator
        + "- fake task bullet"
    )

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == set()
    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](raw_text) == ()


@pytest.mark.parametrize("line_ending", ["\n", "\r", "\r\n"])
def test_markdown_heading_and_bullet_scanners_accept_actual_markdown_line_endings(
    line_ending: str,
) -> None:
    raw_text = (
        "ordinary paragraph"
        + line_ending
        + "#### 7.1. Actual heading"
        + line_ending
        + "- actual task bullet"
    )

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == {
        "7.1. Actual heading"
    }
    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](raw_text) == (
        "- actual task bullet",
    )


@pytest.mark.parametrize(
    "path",
    ["x" * 4096, "é" * 2048],
)
def test_structured_filter_projection_accepts_exact_4096_path_limits(path: str) -> None:
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    assert verify(
        "exact-path-limit",
        [{"source_path": path, "raw_text": "- [ ] task"}],
        literal_line_markers=("- [ ] ",),
    ) == 1


def test_markdown_heading_and_bullet_scanners_ignore_multiline_html_comments() -> None:
    raw_text = (
        "<!-- commented example\n"
        "#### 7.1. Fake heading\n"
        "- fake task bullet\n"
        "-->\n"
        "#### 7.1. Actual heading\n"
        "- actual task bullet\n"
    )

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == {
        "7.1. Actual heading"
    }
    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](raw_text) == (
        "- actual task bullet",
    )


def test_markdown_scanners_preserve_comment_tokens_inside_single_line_code_spans() -> None:
    tick = chr(96)
    raw_text = (
        "#### 7.1. Actual heading " + tick + "<!-- literal code -->" + tick + "\n"
        "- [ ] actual task " + tick + "<!-- literal code -->" + tick + "\n"
    )

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == {
        "7.1. Actual heading " + tick + "<!-- literal code -->" + tick
    }
    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](raw_text) == (
        "- [ ] actual task " + tick + "<!-- literal code -->" + tick,
    )


def test_markdown_scanner_closes_code_span_after_backslash_before_comment() -> None:
    tick = chr(96)
    raw_text = (
        "#### Actual heading "
        + tick + "code" + chr(92) + tick
        + "<!-- hidden suffix -->tail" + tick + "\n"
    )
    expected = "Actual heading " + tick + "code" + chr(92) + tick + "tail" + tick

    visible_lines = _RUNNER_NAMESPACE["_markdown_lines_outside_fenced_blocks"](raw_text)
    assert visible_lines == ["#### " + expected]
    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == {expected}


def test_markdown_scanners_do_not_treat_escaped_backticks_as_code_spans() -> None:
    escaped_tick = chr(92) + chr(96)
    raw_text = (
        "#### 7.1. Heading with escaped " + escaped_tick
        + " token <!-- hidden suffix -->\n"
        + "- [ ] task with escaped " + escaped_tick
        + " token <!-- hidden suffix -->\n"
    )

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == {
        "7.1. Heading with escaped " + escaped_tick + " token"
    }
    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](raw_text) == (
        "- [ ] task with escaped " + escaped_tick + " token ",
    )


def test_markdown_scanners_leave_unmatched_backticks_literal_across_lines() -> None:
    raw_text = (
        chr(96) + "unmatched opening delimiter\n"
        "#### 7.1. Actual heading\n"
        "- [ ] actual task\n"
    )

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == {
        "7.1. Actual heading"
    }
    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](raw_text) == (
        "- [ ] actual task",
    )


def test_markdown_scanners_preserve_visible_content_around_inline_html_comments() -> None:
    raw_text = "#### Actual heading <!-- not a heading -->\n- actual task <!-- not another task -->\n"

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == {"Actual heading"}
    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](raw_text) == (
        "- actual task ",
    )


def test_markdown_scanner_handles_many_inline_comments_without_prefix_rescans() -> None:
    segments = [f"word<!-- hidden {index} -->" for index in range(8192)]
    raw_text = "#### Visible " + " ".join(segments) + " ending\n"
    expected_heading = "Visible " + " ".join("word" for _ in segments) + " ending"

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == {expected_heading}


def test_markdown_scanners_do_not_open_fences_inside_html_comments() -> None:
    raw_text = (
        "<!-- commented example\n"
        "```markdown\n"
        "#### 7.1. Fake heading\n"
        "- fake task bullet\n"
        "```\n"
        "-->\n"
        "#### 7.1. Actual heading\n"
        "- actual task bullet\n"
    )

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == {
        "7.1. Actual heading"
    }
    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](raw_text) == (
        "- actual task bullet",
    )


@pytest.mark.parametrize(
    "relative_path",
    [
        "../outside.md",
        "C:/outside.md",
        "C:outside.md",
        "folder/" + chr(0x7F) + "note.md",
        "x" * 4097,
        "folder/" + chr(0xD800) + "note.md",
    ],
)
def test_source_identity_inventory_rejects_noncanonical_path_before_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relative_path: str,
) -> None:
    import sys
    from types import ModuleType

    source_root = tmp_path / "ГП"
    source_root.mkdir()
    database = tmp_path / "identity.sqlite"
    database.touch()
    reader_calls: list[str] = []

    indexer = ModuleType("sfra_indexer")
    indexer.__path__ = []
    indexer.read_vault_markdown_file = lambda _root, path: reader_calls.append(path)
    indexer.parse_markdown = lambda *_args, **_kwargs: None
    indexer.source_address_node_ids = lambda *_args, **_kwargs: {}
    monkeypatch.setitem(sys.modules, "sfra_indexer", indexer)

    verify = _RUNNER_NAMESPACE["verify_source_node_identity_inventory"]
    with pytest.raises(PilotFailure, match="source path|source Markdown path"):
        verify(
            database,
            source_root,
            [source_root / relative_path],
        )

    assert reader_calls == []


def test_node_id_collision_scan_rejects_file_outside_pinned_root_before_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from types import ModuleType

    source_root = tmp_path / "ГП"
    source_root.mkdir()
    outside_file = tmp_path / "outside.md"
    reader_calls: list[str] = []

    indexer = ModuleType("sfra_indexer")
    indexer.__path__ = []
    indexer.read_vault_markdown_file = lambda _root, path: reader_calls.append(path)
    indexer.parse_markdown = lambda *_args, **_kwargs: None
    indexer.source_address_node_ids = lambda *_args, **_kwargs: {}
    identity = ModuleType("sfra_indexer.identity")
    identity.deterministic_node_id = lambda *_args, **_kwargs: "node_" + "a" * 64
    monkeypatch.setitem(sys.modules, "sfra_indexer", indexer)
    monkeypatch.setitem(sys.modules, "sfra_indexer.identity", identity)

    scan = _RUNNER_NAMESPACE["scan_node_id_collisions"]
    with pytest.raises(PilotFailure, match="source Markdown path is outside the pinned root"):
        scan(source_root, [outside_file])

    assert reader_calls == []


@pytest.mark.parametrize(
    "relative_path",
    ["x" * 4096, "é" * 2048],
)
def test_canonical_source_path_validator_accepts_exact_4096_utf8_byte_limit(
    relative_path: str,
) -> None:
    validate = _RUNNER_NAMESPACE["validate_canonical_source_path"]
    encoded = validate(relative_path)
    assert len(relative_path.encode("utf-8")) == 4096
    assert encoded == relative_path.encode("utf-8")


def test_canonical_source_path_validator_rejects_4097_utf8_bytes() -> None:
    validate = _RUNNER_NAMESPACE["validate_canonical_source_path"]
    with pytest.raises(PilotFailure, match="configured byte limit"):
        validate("é" * 2049)


def test_markdown_scanners_do_not_promote_text_after_leading_inline_html_comments() -> None:
    raw_text = (
        "<!-- hidden prefix -->#### 7.1. Fake heading\n"
        "<!-- hidden prefix -->- fake task bullet\n"
        "  <!-- hidden prefix -->#### 7.2. Also fake\n"
        "  <!-- hidden prefix -->- also fake task\n"
        "#### 7.3. Actual heading\n"
        "- actual task bullet\n"
    )

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == {
        "7.3. Actual heading"
    }
    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](raw_text) == (
        "- actual task bullet",
    )


def test_markdown_scanners_accept_visible_markdown_before_inline_html_comment() -> None:
    raw_text = "#### 7.1. Actual heading <!-- hidden suffix -->\n- actual task <!-- hidden suffix -->\n"

    assert _RUNNER_NAMESPACE["_markdown_heading_texts"](raw_text) == {
        "7.1. Actual heading"
    }
    assert _RUNNER_NAMESPACE["_markdown_bullet_inventory"](raw_text) == (
        "- actual task ",
    )


@pytest.mark.parametrize(
    "path",
    ["1:notes.md", "_:notes.md", "é:notes.md"],
)
def test_canonical_source_path_validator_accepts_non_drive_colon_prefixes(path: str) -> None:
    validate = _RUNNER_NAMESPACE["validate_canonical_source_path"]
    encoded = validate(path)
    assert encoded == path.encode("utf-8")
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    assert verify(
        "non-drive-colon-path",
        [{"source_path": path, "raw_text": "- [ ] task"}],
        literal_line_markers=("- [ ] ",),
    ) == 1


@pytest.mark.parametrize(
    "path",
    ["C:notes.md", "c:notes.md"],
)
def test_canonical_source_path_validator_rejects_windows_drive_relative_paths(path: str) -> None:
    validate = _RUNNER_NAMESPACE["validate_canonical_source_path"]
    with pytest.raises(PilotFailure, match="canonical relative POSIX"):
        validate(path)



def test_query_summary_rows_render_filter_only_cases_without_read_fields() -> None:
    filter_only = {
        "case": "structured-explicit-task-marker-search",
        "matched_path": None,
        "read_outcome": "NOT_RUN_FILTER_ONLY",
        "excluded_paths": ["excluded/note.md"],
        "literal_line_markers": ["- [ ] "],
        "b1_included_count": 2,
        "w1_projected_item_count": 2,
        "search_outcome": "COMPLETED",
        "search_projection_content_status": "included",
    }
    content_case = {
        "case": "search-and-read",
        "matched_path": "tasks/open.md",
        "source_identity_sha256": "sha256:" + "a" * 64,
        "identity_verified_across_search_b1_w1_read": True,
        "search_candidate_count": 1,
        "read_outcome": "COMPLETED",
        "node_read_status": "ok",
        "document_read_status": "ok",
        "context_pack_status": "ok",
        "included": 1,
        "deferred": 0,
        "stable_node_id_on_fresh_build": True,
        "search_outcome": "COMPLETED",
        "search_projection_content_status": "included",
        "read_source_bytes": 123,
    }

    filter_row = format_query_summary_row(filter_only)
    content_row = format_query_summary_row(content_case)

    assert "| case-01 | filter-only | not run | not run |" in filter_row
    assert "source-path exclusion, task-marker exclusion; B1=2; W1=2" in filter_row
    identity = "sha256:" + "a" * 64
    assert (
        "| case-01 | COMPLETED (1 candidates) | ok | ok | ok (1 / 0) | "
        + identity + " |"
    ) == content_row
    assert "tasks/open.md" not in content_row
    assert (
        "| case-01 | COMPLETED | NOT_RUN_FILTER_ONLY | n/a | included | n/a |"
        == format_w1_offline_summary_row(filter_only)
    )
    assert (
        "| case-01 | COMPLETED | COMPLETED | 123 | included | "
        + identity + " |"
    ) == format_w1_offline_summary_row(content_case)


def test_query_summary_row_escapes_markdown_table_delimiters() -> None:
    item = {
        "case": "content|case",
        "matched_path": "tasks/a|b.md",
        "source_identity_sha256": "sha256:" + "b" * 64,
        "identity_verified_across_search_b1_w1_read": True,
        "read_outcome": "COMPLETED",
        "node_read_status": "ok",
        "document_read_status": "ok",
        "context_pack_status": "ok",
        "included": 1,
        "deferred": 0,
        "stable_node_id_on_fresh_build": True,
    }

    row = format_query_summary_row(item)
    assert "case-01" in row
    assert "content|case" not in row
    assert "tasks/a|b.md" not in row
    assert "sha256:" + "b" * 64 in row



def test_completed_search_read_pair_count_excludes_filter_only_cases() -> None:
    results = [
        {"search_outcome": "COMPLETED", "read_outcome": "COMPLETED"},
        {"search_outcome": "COMPLETED", "read_outcome": "NOT_RUN_FILTER_ONLY"},
        {"search_outcome": "FAILED", "read_outcome": "COMPLETED"},
        {"search_outcome": "COMPLETED", "read_outcome": "COMPLETED"},
    ]

    assert count_completed_search_read_pairs(results) == 2

def test_task_marker_filter_preserves_same_verified_candidate_across_search_b1_and_w1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from types import ModuleType

    package = ModuleType("sfra_context_builder")
    package.__path__ = []
    validation = ModuleType("sfra_context_builder.validation")
    validation.has_literal_task_marker = lambda raw_text, markers: any(
        line.startswith(marker)
        for line in raw_text.splitlines()
        for marker in markers
    )
    monkeypatch.setitem(sys.modules, "sfra_context_builder", package)
    monkeypatch.setitem(sys.modules, "sfra_context_builder.validation", validation)

    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    retrieval_items = _RUNNER_NAMESPACE["_retrieval_candidate_projection_items"]
    verified_identities = _RUNNER_NAMESPACE["_verified_content_identities"]
    markers = ("- [ ] ", "TODO:")
    task_text = "- [ ] Сверить решение с исходным документом.\n"
    task_digest = "sha256:" + hashlib.sha256(task_text.encode("utf-8")).hexdigest()
    task_identity = ("Проекты/Открытые задачи.md", "node_" + "a" * 64, task_digest)
    task = {
        "source_path": task_identity[0],
        "node_id": task_identity[1],
        "content_hash": task_identity[2],
        "raw_text": task_text,
        "inclusion_reason": "retrieval_candidate",
    }
    parent = {
        "source_path": "Проекты/Контекст.md",
        "node_id": "node_" + "b" * 64,
        "content_hash": "sha256:" + hashlib.sha256(
            "## Общий контекст без задачи\n".encode("utf-8")
        ).hexdigest(),
        "raw_text": "## Общий контекст без задачи\n",
        "inclusion_reason": "required_parent_context",
    }

    # SearchVault returns the task as a retrieval hit. B1 and W1 retain that
    # exact content identity and may additionally carry a non-task parent as
    # explicitly classified required context.
    search_candidates = [dict(task)]
    b1_included = [dict(task), dict(parent)]
    w1_projected = [dict(task), dict(parent)]

    assert verify(
        "SearchVault positive task-marker candidate",
        search_candidates,
        literal_line_markers=markers,
    ) == 1
    assert verify(
        "B1 included source-path boundary",
        b1_included,
        check_markers=False,
    ) == 2
    assert verify(
        "W1 projected source-path boundary",
        w1_projected,
        check_markers=False,
    ) == 2

    b1_retrieval = retrieval_items(b1_included)
    w1_retrieval = retrieval_items(w1_projected)
    assert [item["node_id"] for item in b1_retrieval] == [task_identity[1]]
    assert [item["node_id"] for item in w1_retrieval] == [task_identity[1]]
    assert verify(
        "B1 positive retrieval task-marker candidate",
        b1_retrieval,
        literal_line_markers=markers,
    ) == 1
    assert verify(
        "W1 positive retrieval task-marker candidate",
        w1_retrieval,
        literal_line_markers=markers,
    ) == 1

    assert verified_identities(search_candidates) == (task_identity,)
    assert verified_identities(b1_retrieval) == (task_identity,)
    assert verified_identities(w1_retrieval) == (task_identity,)
    assert b1_included[1]["inclusion_reason"] == "required_parent_context"
    assert w1_projected[1]["inclusion_reason"] == "required_parent_context"

@pytest.mark.parametrize("indent", ["    ", "\t"], ids=("four-spaces", "tab"))
def test_indented_code_blocks_cannot_supply_semantic_or_structural_evidence(indent):
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    headings = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullets = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = (
        "Visible introduction.\n\n"
        + indent + "hidden-evidence-token\n"
        + indent + "## Hidden code heading\n"
        + indent + "- [ ] hidden code task\n\n"
        + "## Visible heading\n"
        + "- [ ] Visible task"
    )

    assert "hidden-evidence-token" not in project(raw_text).casefold()
    assert headings(raw_text) == {"Visible heading"}
    assert bullets(raw_text) == ("- [ ] Visible task",)

def test_indented_html_block_content_remains_semantically_visible():
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    raw_text = (
        '<div class="visible-note">\n'
        "    visible-html-content-token\n"
        "</div>\n\n"
        "    hidden-indented-code-token"
    )
    visible = project(raw_text).casefold()

    assert "visible-html-content-token" in visible
    assert "hidden-indented-code-token" not in visible

def test_multiline_markdown_code_spans_remain_semantically_visible_and_escape_literal_html():
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    raw_text = (
        "Visible before.\n"
        "`literal code starts\n"
        "<script>multiline-code-evidence-token</script>\n"
        "[code link](https://example.test/multiline-code-destination)\n"
        "and ends` visible after."
    )

    visible = project(raw_text).casefold()
    assert "multiline-code-evidence-token" in visible
    assert "multiline-code-destination" in visible
    assert "visible after" in visible

def test_multiline_markdown_code_spans_cannot_supply_structural_heading_or_task_evidence():
    headings = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullets = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = (
        "Visible opening.\n"
        "`code span starts\n"
        "## Hidden code heading\n"
        "- [ ] hidden code task\n"
        "and ends`\n"
        "## Visible heading\n"
        "- [ ] visible task"
    )

    assert headings(raw_text) == {"Visible heading"}
    assert bullets(raw_text) == ("- [ ] visible task",)

def test_multiline_code_span_literal_html_comments_remain_semantically_visible():
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    raw_text = (
        "Visible before.\n"
        "`code span opens\n"
        "<!-- literal-html-comment-token -->\n"
        "<div>literal-html-element-token</div>\n"
        "and closes` Visible after."
    )
    visible = project(raw_text).casefold()

    assert "literal-html-comment-token" in visible
    assert "literal-html-element-token" in visible
    assert "visible after" in visible

def test_multiline_code_span_html_comment_content_is_not_structural_evidence():
    headings = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullets = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = (
        "Visible before.\n"
        "`code span opens\n"
        "<!--\n"
        "## Hidden comment heading\n"
        "- [ ] hidden comment task\n"
        "-->\n"
        "<div>\n"
        "## Hidden HTML heading\n"
        "- [ ] hidden HTML task\n"
        "</div>\n"
        "and closes`\n"
        "## Visible heading\n"
        "- [ ] visible task"
    )

    assert headings(raw_text) == {"Visible heading"}
    assert bullets(raw_text) == ("- [ ] visible task",)

@pytest.mark.parametrize(
    "hidden_markup",
    [
        "<div hidden>hidden-evidence-token</div>",
        '<span style="display:none !important">hidden-evidence-token</span>',
        '<div style="visibility:collapse">hidden-evidence-token</div>',
        '<span style="opacity: 0">hidden-evidence-token</span>',
        '<span style="display:none" style="display:block">hidden-evidence-token</span>',
        '<svg display="none"><text>hidden-evidence-token</text></svg>',
        '<svg><text visibility="hidden">hidden-evidence-token</text></svg>',
        '<svg><text opacity="0">hidden-evidence-token</text></svg>',
        "<dialog>hidden-evidence-token</dialog>",
    ],
    ids=(
        "hidden-attribute",
        "display-none",
        "visibility-collapse",
        "opacity-zero",
        "duplicate-style-attributes",
        "svg-display-none",
        "svg-visibility-hidden",
        "svg-opacity-zero",
        "closed-dialog",
    ),
)
def test_visible_markdown_projection_ignores_hidden_html_attributes(hidden_markup):
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    visible = project(hidden_markup).casefold()
    assert "hidden-evidence-token" not in visible

@pytest.mark.parametrize(
    ("quote_prefix", "fence"),
    [
        ("> ", "```"),
        (" > ", "~~~"),
        ("> > ", "```"),
        ("   > ", "~~~"),
    ],
)
def test_blockquoted_fenced_code_cannot_supply_semantic_or_structural_evidence(
    quote_prefix,
    fence,
):
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    heading_inventory = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullet_inventory = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    quoted_code = (
        fence + "text",
        "hidden-evidence-token",
        "## Hidden subheading",
        "- [ ] hidden task",
        fence,
    )
    raw_text = "\n".join(
        quote_prefix + line for line in quoted_code
    ) + "\nVisible semantic evidence.\n## Visible heading\n- [ ] Visible task"

    visible = project(raw_text).casefold()
    assert "hidden-evidence-token" not in visible
    assert heading_inventory(raw_text) == {"Visible heading"}
    assert bullet_inventory(raw_text) == ("- [ ] Visible task",)

@pytest.mark.parametrize(
    ("container_prefix", "content_prefix", "fence"),
    [
        ("- ", "  ", "```"),
        ("  - ", "    ", "~~~"),
        ("> - ", ">   ", "```"),
        ("> > 1. ", "> >    ", "~~~"),
    ],
)
def test_list_nested_fenced_code_cannot_supply_semantic_or_structural_evidence(
    container_prefix,
    content_prefix,
    fence,
):
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    heading_inventory = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullet_inventory = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = "\n".join(
        [
            container_prefix + fence + "text",
            content_prefix + "hidden-list-evidence-token",
            content_prefix + "## Hidden list subheading",
            content_prefix + "- [ ] hidden list task",
            content_prefix + fence,
            "Visible semantic evidence.",
            "## Visible heading",
            "- [ ] Visible task",
        ]
    )

    visible = project(raw_text).casefold()
    assert "hidden-list-evidence-token" not in visible
    assert heading_inventory(raw_text) == {"Visible heading"}
    assert bullet_inventory(raw_text) == ("- [ ] Visible task",)

@pytest.mark.parametrize(
    ("container_prefix", "content_prefix", "fence"),
    [
        ("- > ", "  > ", "```"),
        ("> - > ", ">   > ", "~~~"),
    ],
    ids=("blockquote-inside-list", "nested-list-and-blockquotes"),
)
def test_fenced_code_closes_with_list_and_blockquote_in_either_order(
    container_prefix,
    content_prefix,
    fence,
):
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    heading_inventory = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullet_inventory = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = "\n".join(
        [
            container_prefix + fence + "text",
            content_prefix + "hidden-evidence-token",
            content_prefix + "## Hidden subheading",
            content_prefix + "- [ ] hidden task",
            content_prefix + fence,
            "Visible semantic evidence.",
            "## Visible heading",
            "- [ ] Visible task",
        ]
    )

    visible = project(raw_text).casefold()
    assert "hidden-evidence-token" not in visible
    assert "visible semantic evidence" in visible
    assert heading_inventory(raw_text) == {"Visible heading"}
    assert bullet_inventory(raw_text) == ("- [ ] Visible task",)

def test_full_corpus_preflight_summary_emits_aggregates_not_source_paths() -> None:
    summarize = _RUNNER_NAMESPACE["summarize_full_corpus_preflight"]
    private_source_path = "ГП/Внутренние заметки/Не публиковать.md"
    summary = summarize(
        {
            "documents": 12,
            "nodes": 480,
            "base_address_duplicate_count": 3,
            "disambiguated_node_count": 3,
            "colliding_documents": [private_source_path],
            "colliding_document_count": 1,
            "colliding_documents_truncated": False,
            "colliding_documents_sha256": "sha256:" + "a" * 64,
        },
        {"unique_node_ids": 480},
    )

    assert summary == {
        "markdown_documents": 12,
        "structural_nodes": 480,
        "base_address_duplicate_count": 3,
        "disambiguated_node_count": 3,
        "unresolved_collision_count": 0,
        "final_unique_node_ids": 480,
        "colliding_document_count": 1,
        "colliding_documents_truncated": False,
        "colliding_documents_sha256": "sha256:" + "a" * 64,
    }
    assert private_source_path not in repr(summary)
    assert "colliding_documents" not in summary



def test_query_report_projection_redacts_source_paths_and_node_ids_but_retains_identity_hash():
    project = _RUNNER_NAMESPACE["project_query_case_for_report"]
    private_path = "ГП/Закрытая папка/Unique source marker.md"
    private_heading = "Distinctive private heading marker"
    private_node_id = "node_" + "f" * 64
    private_case_label = "hogwarts-profile-and-faculties"
    identity_hash = "sha256:" + "e" * 64
    item = {
        "case": private_case_label,
        "target_path": private_path,
        "matched_path": private_path,
        "target_node_id_in_b1_included": private_node_id,
        "target_node_id_in_w1_search_projection": private_node_id,
        "excluded_paths": [private_path],
        "excluded_source_filter_prior_visible_path": private_path,
        "marker_filter_prior_non_task_node_path": private_path,
        "source_identity_sha256": identity_hash,
        "identity_verified_across_search_b1_w1_read": True,
        "expected_search_content": {
            "heading_depth": 2,
            "task_bullet_count": 3,
            "required_subheading_count": 1,
            "exact_task_bullets_verified": True,
            "verified_content_term_count": 4,
        },
        "search_outcome": "COMPLETED",
        "search_candidate_count": 7,
        "read_outcome": "COMPLETED",
        "node_read_status": "ok",
        "document_read_status": "ok",
        "context_pack_status": "ok",
        "included": 1,
        "deferred": 0,
        "stable_node_id_on_fresh_build": True,
        "read_source_bytes": 2048,
        "search_projection_content_status": "included",
        "comments_written_to_github": False,
    }

    projected = project(item)
    report = json.dumps(
        {
            "queries": [projected],
            "w1_offline": {"cases": [projected]},
        },
        ensure_ascii=False,
    )
    query_summary = format_query_summary_row(item)
    w1_summary = format_w1_offline_summary_row(item)

    for private_value in (private_path, private_heading, private_node_id, private_case_label):
        assert private_value not in report
        assert private_value not in query_summary
        assert private_value not in w1_summary
    assert identity_hash in report
    assert identity_hash in query_summary
    assert identity_hash in w1_summary
    assert projected["case"] == "case-01"
    assert project(item, 8)["case"] == "case-08"
    assert projected["identity_verified_across_search_b1_w1_read"] is True
    assert projected["expected_search_content"] == {
        "heading_depth": 2,
        "task_bullet_count": 3,
        "required_subheading_count": 1,
        "exact_task_bullets_verified": True,
        "verified_content_term_count": 4,
    }
    assert "matched_path" not in projected
    assert "target_path" not in projected
    assert "target_node_id_in_b1_included" not in projected
    assert "excluded_paths" not in projected


def test_source_identity_sha256_binds_path_heading_node_id_and_content_hash():
    digest = _RUNNER_NAMESPACE["source_identity_sha256"]
    path = "ГП/Docs/verified.md"
    headings = ("Main section", "Verified subsection")
    node_id = "node_" + "a" * 64
    content_hash = "sha256:" + "b" * 64

    baseline = digest(path, headings, node_id, content_hash)
    assert baseline.startswith("sha256:")
    assert digest(path, headings, node_id, content_hash) == baseline
    assert digest("ГП/Docs/other.md", headings, node_id, content_hash) != baseline
    assert digest(path, ("Main section", "Other subsection"), node_id, content_hash) != baseline
    assert digest(path, headings, "node_" + "c" * 64, content_hash) != baseline
    assert digest(path, headings, node_id, "sha256:" + "d" * 64) != baseline



def test_failure_report_exposes_only_fixed_stage_case_and_phase_codes() -> None:
    set_pilot_diagnostic_context("w1_case", 7)
    try:
        set_pilot_diagnostic_phase("semantic_body")
        report = format_failure_report(
            PilotFailure(
                "private source path, heading, query, node identifier and source text"
            )
        )
        assert json.loads(report) == {
            "status": "failed",
            "error_code": "PILOT_VALIDATION_FAILED",
            "stage": "w1_case",
            "case": "case-07",
            "phase": "semantic_body",
        }
        for private_value in (
            "private source path",
            "heading",
            "query",
            "node identifier",
            "source text",
        ):
            assert private_value not in report
    finally:
        set_pilot_diagnostic_context("startup")


def test_find_candidate_reports_only_fixed_phase_and_aggregate_counts_for_split_terms() -> None:
    find = _RUNNER_NAMESPACE["find_candidate"]
    candidates = [
        SimpleNamespace(
            source_path="source/note.md",
            heading_path=("Expected heading",),
            raw_text="first marker only",
        ),
        SimpleNamespace(
            source_path="source/note.md",
            heading_path=("Expected heading",),
            raw_text="second marker only",
        ),
        SimpleNamespace(
            source_path="other/note.md",
            heading_path=("Expected heading",),
            raw_text="private unrelated material",
        ),
    ]
    set_pilot_diagnostic_context("w1_case", 2)
    try:
        with pytest.raises(PilotFailure):
            find(
                SimpleNamespace(batch=SimpleNamespace(candidates=candidates)),
                "source/note.md",
                expected_heading="Expected heading",
                expected_content_terms=("first marker", "second marker"),
            )
        report = json.loads(
            format_failure_report(PilotFailure("private source data must not be emitted"))
        )
        assert report == {
            "status": "failed",
            "error_code": "PILOT_VALIDATION_FAILED",
            "stage": "w1_case",
            "case": "case-02",
            "phase": "candidate_body_missing",
            "candidate_counts": {
                "candidate_count": 3,
                "path_match_count": 2,
                "heading_match_count": 2,
                "body_match_count": 0,
                "raw_text_present_count": 3,
                "term_match_counts": [1, 1],
            },
        }
        assert "first marker" not in json.dumps(report)
        assert "second marker" not in json.dumps(report)
        assert "private source data" not in json.dumps(report)
    finally:
        set_pilot_diagnostic_context("startup")


def test_pilot_candidate_diagnostic_counts_reject_private_or_unbounded_values() -> None:
    set_pilot_diagnostic_context("w1_case", 1)
    try:
        with pytest.raises(ValueError, match="invalid pilot candidate diagnostic counts"):
            set_pilot_candidate_counts({
                "candidate_count": 1,
                "path_match_count": 1,
                "heading_match_count": 1,
                "body_match_count": 0,
                "raw_text_present_count": 1,
                "term_match_counts": [1],
                "source_path": "private/path.md",
            })
        with pytest.raises(ValueError, match="invalid pilot candidate diagnostic counts"):
            set_pilot_candidate_counts({
                "candidate_count": 1000,
                "path_match_count": 1,
                "heading_match_count": 1,
                "body_match_count": 0,
                "raw_text_present_count": 1,
                "term_match_counts": [1],
            })
    finally:
        set_pilot_diagnostic_context("startup")


def test_failure_report_rejects_unregistered_diagnostic_stage() -> None:
    with pytest.raises(ValueError, match="unknown pilot diagnostic stage"):
        set_pilot_diagnostic_context("private-source-path")


@pytest.mark.parametrize(
    "stage",
    ("recovery_workspace_cleanup", "recovery_snapshot_build"),
)
def test_failure_report_accepts_fixed_recovery_stages(stage: str) -> None:
    set_pilot_diagnostic_context(stage)
    try:
        report = json.loads(
            format_failure_report(PilotFailure("private source data must not be emitted"))
        )
        assert report == {
            "status": "failed",
            "error_code": "PILOT_VALIDATION_FAILED",
            "stage": stage,
        }
        assert "private source data" not in json.dumps(report)
    finally:
        set_pilot_diagnostic_context("startup")


def test_failure_report_rejects_unregistered_diagnostic_phase() -> None:
    set_pilot_diagnostic_context("w1_case", 1)
    try:
        with pytest.raises(ValueError, match="unknown pilot diagnostic phase"):
            set_pilot_diagnostic_phase("private-source-path")
    finally:
        set_pilot_diagnostic_context("startup")




def test_every_substantive_pilot_case_requires_visible_body_evidence() -> None:
    specs = build_pilot_case_specs()
    assert len(specs) == 9
    assert validate_semantic_case_specs(specs) == 7

    by_label = {spec["label"]: spec for spec in specs}
    expected = {
        "crown-role-1944": ("формально", "демонстративной"),
        "dumbledore-protector-role-1944": ("полномочия", "сфокусированы"),
        "hogwarts-profile-and-faculties": ("профиль", "факультет"),
        "harry-potter-character-profile": ("импульсив", "неудач"),
        "postwar-portal-network": ("портальн", "священн"),
    }
    for label, terms in expected.items():
        assert tuple(by_label[label]["expected_content_terms"]) == terms

    assert by_label["crown-role-1944"]["expected_heading"] == (
        "Роль Короны в двойной системе (с 1944 года)"
    )
    assert by_label["crown-role-1944"]["query"] == " ".join(
        by_label["crown-role-1944"]["expected_content_terms"]
    )
    assert by_label["dumbledore-protector-role-1944"]["expected_heading"] == (
        "Роль Дамблдора (Защитник Государства) в двойной системе (с 1944 года)"
    )
    assert by_label["dumbledore-protector-role-1944"]["query"] == " ".join(
        by_label["dumbledore-protector-role-1944"]["expected_content_terms"]
    )

    for spec in specs:
        if spec.get("filter_only") is True:
            continue
        assert spec.get("expected_content_terms") or spec.get("expected_bullets")


def test_semantic_case_spec_validator_rejects_path_only_cases_and_keeps_filter_only_cases() -> None:
    with pytest.raises(PilotFailure, match="no visible body content assertion"):
        validate_semantic_case_specs((
            {"label": "path-only", "expected_path": "History/example.md"},
        ))
    assert validate_semantic_case_specs((
        {"label": "filter-only", "filter_only": True},
    )) == 0


def test_find_candidate_does_not_count_expected_terms_in_heading_only() -> None:
    find = _RUNNER_NAMESPACE["find_candidate"]
    candidate = SimpleNamespace(
        source_path="source/note.md",
        heading_path=("Dumbledore and Crown",),
        raw_text="## Dumbledore and Crown\nUnrelated body text.",
    )
    result = SimpleNamespace(batch=SimpleNamespace(candidates=[candidate]))
    with pytest.raises(
        PilotFailure,
        match="expected path and heading and expected content not retrieved",
    ):
        find(
            result,
            "source/note.md",
            expected_heading="Dumbledore and Crown",
            expected_content_terms=("Dumbledore",),
        )


def test_require_expected_search_content_rejects_terms_present_only_in_headings() -> None:
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    heading = "Dumbledore and Crown"
    raw_text = "## Dumbledore and Crown\nUnrelated body text."
    digest = _RUNNER_NAMESPACE["sha256_text"](raw_text)
    candidate = SimpleNamespace(
        node_id="heading-only-node",
        content_hash=digest,
        heading_path=(heading,),
        raw_text=raw_text,
    )
    included = [{
        "node_id": "heading-only-node",
        "content_hash": digest,
        "heading_path": [heading],
        "raw_text": raw_text,
    }]
    projected = [{
        "node_id": "heading-only-node",
        "content_hash": digest,
        "heading_path": [heading],
        "raw_text": raw_text,
    }]
    with pytest.raises(
        PilotFailure,
        match="omitted expected visible body content term",
    ):
        require(
            "heading-only-case",
            candidate,
            included,
            projected,
            expected_heading=heading,
            expected_content_terms=("Dumbledore",),
        )



def test_expected_pilot_source_paths_must_exist_in_pinned_markdown_inventory() -> None:
    specs = (
        {"label": "case-01", "expected_path": "History/actual-document.md"},
        {"label": "case-02", "expected_path": "History/actual-document.md"},
        {"label": "case-03", "filter_only": True},
    )
    assert validate_expected_pilot_source_paths(
        specs,
        {"History/actual-document.md"},
    ) == 2

    with pytest.raises(
        PilotFailure,
        match="expected source path is absent from the pinned Markdown inventory",
    ):
        validate_expected_pilot_source_paths(
            ({"label": "case-04", "expected_path": "History/typo-document.md"},),
            {"History/actual-document.md"},
        )


def test_expected_pilot_source_path_preflight_rejects_noncanonical_paths() -> None:
    with pytest.raises(PilotFailure, match="expected source path is not canonical"):
        validate_expected_pilot_source_paths(
            ({"label": "case-05", "expected_path": "../outside.md"},),
            {"outside.md"},
        )
