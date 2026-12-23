from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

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


def test_find_candidate_requires_the_requested_heading_and_semantic_terms() -> None:
    find_candidate = _RUNNER_NAMESPACE["find_candidate"]
    requested = SimpleNamespace(
        source_path="Хоггвартс/Состояние учеников.md",
        heading_path=("Модель состояния учеников", "7. Что установлено и что ещё требует решения"),
        raw_text="Сохраняются ли приобретённые привычки и практические навыки.",
    )
    sibling = SimpleNamespace(
        source_path="Хоггвартс/Состояние учеников.md",
        heading_path=("Модель состояния учеников", "6. Что позволит ученикам сопротивляться саботажу"),
        raw_text="Приобретённые привычки не упоминаются здесь.",
    )
    result = SimpleNamespace(batch=SimpleNamespace(candidates=[sibling, requested]))

    selected, count = find_candidate(
        result,
        "Хоггвартс/Состояние учеников.md",
        expected_heading="7. Что установлено и что ещё требует решения",
        expected_content_terms=("приобретённые привычки", "практические навыки"),
    )

    assert selected is requested
    assert count == 2


def test_find_candidate_rejects_a_matching_path_with_the_wrong_heading() -> None:
    find_candidate = _RUNNER_NAMESPACE["find_candidate"]
    sibling = SimpleNamespace(
        source_path="Хоггвартс/Состояние учеников.md",
        heading_path=("Модель состояния учеников", "6. Что позволит ученикам сопротивляться саботажу"),
        raw_text="Содержимое другого раздела.",
    )
    result = SimpleNamespace(batch=SimpleNamespace(candidates=[sibling]))

    with pytest.raises(PilotFailure, match="expected path and heading not retrieved"):
        find_candidate(
            result,
            "Хоггвартс/Состояние учеников.md",
            expected_heading="7. Что установлено и что ещё требует решения",
        )


def test_build_search_vault_payload_preserves_typed_structured_filters() -> None:
    build_payload = _RUNNER_NAMESPACE["build_search_vault_payload"]
    excluded_paths = [
        "Хоггвартс/Устройство Хогвартса.md",
        "разобрать/Не использовать.md",
    ]
    markers = ["- [ ] ", "- [x] ", "TODO:", "FIXME:"]
    spec = {
        "label": "typed-filter-contract",
        "query": "Search prose intentionally says nothing about filters",
        "search_budget_tokens": 4500,
        "excluded_paths": excluded_paths,
        "literal_line_markers": markers,
    }

    payload = build_payload(spec)

    assert payload == {
        "query": spec["query"],
        "task": "Read-only W1 quality pilot typed-filter-contract",
        "budget_tokens": 4500,
        "excluded_paths": excluded_paths,
        "literal_line_markers": markers,
    }
    assert payload["excluded_paths"] is not excluded_paths
    assert payload["literal_line_markers"] is not markers


def test_structured_filter_projection_accepts_only_included_marker_matches() -> None:
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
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
        "synthetic-filter",
        items,
        excluded_paths=("Хоггвартс/Устройство Хогвартса.md",),
        literal_line_markers=("- [ ] ", "TODO:"),
    ) == 2


@pytest.mark.parametrize(
    ("items", "excluded_paths", "markers", "expected"),
    [
        (
            [{"source_path": "Хоггвартс/Устройство Хогвартса.md", "raw_text": "- [ ] задача"}],
            ("Хоггвартс/Устройство Хогвартса.md",),
            ("- [ ] ",),
            "explicitly excluded path",
        ),
        (
            [{"source_path": "Проекты/Задачи.md", "raw_text": "- обычный пункт"}],
            (),
            ("- [ ] ", "TODO:"),
            "does not contain a requested literal task marker",
        ),
        (
            [{"source_path": "", "raw_text": "- [ ] задача"}],
            (),
            ("- [ ] ",),
            "no canonical source path",
        ),
    ],
)
def test_structured_filter_projection_rejects_exclusions_and_false_positives(
    items, excluded_paths, markers, expected
) -> None:
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    with pytest.raises(PilotFailure, match=expected):
        verify(
            "synthetic-filter",
            items,
            excluded_paths=excluded_paths,
            literal_line_markers=markers,
        )


def test_semantic_acceptance_requires_same_exact_node_in_b1_and_w1() -> None:
    verify = _RUNNER_NAMESPACE["require_expected_search_content"]
    heading = "7. Открытые вопросы и направления дальнейшей работы"
    raw_text = (
        "#### 7.1. Магическая система и факультеты\n"
        "- first task\n- second task\n"
        "#### 7.2. Кубок\n"
    )
    candidate = SimpleNamespace(
        node_id="node-1",
        source_path="Хоггвартс/Устройство Хогвартса.md",
        heading_path=(heading,),
        raw_text=raw_text,
        content_hash="sha256:" + "a" * 64,
    )
    b1_item = {
        "node_id": candidate.node_id,
        "source_path": candidate.source_path,
        "heading_path": [heading],
        "raw_text": raw_text,
        "content_hash": candidate.content_hash,
    }
    w1_item = dict(b1_item)

    result = verify(
        "synthetic-register",
        candidate,
        [b1_item],
        [w1_item],
        "included",
        expected_heading=heading,
        expected_bullet_count=2,
        expected_bullets=("- first task", "- second task"),
        expected_subheadings=("7.1. Магическая система и факультеты", "7.2. Кубок"),
    )

    assert result["included_in_b1"] is True
    assert result["included_in_w1"] is True
    assert result["exact_node_identity_preserved"] is True
    assert result["task_bullet_count"] == 2


@pytest.mark.parametrize(
    ("included", "projected", "content_status", "expected"),
    [
        (
            [{"node_id": "sibling", "source_path": "Хоггвартс/Устройство Хогвартса.md"}],
            [{"node_id": "node-1", "source_path": "Хоггвартс/Устройство Хогвартса.md"}],
            "included",
            "selected node must appear exactly once in B1 Context Pack",
        ),
        (
            [{"node_id": "node-1", "source_path": "Хоггвартс/Устройство Хогвартса.md", "heading_path": ["7. Открытые вопросы и направления дальнейшей работы"], "raw_text": "truncated", "content_hash": "sha256:" + "a" * 64}],
            [],
            "included",
            "selected node content is missing or changed in B1 Context Pack",
        ),
        (
            [{"node_id": "node-1", "source_path": "Хоггвартс/Устройство Хогвартса.md", "heading_path": ["7. Открытые вопросы и направления дальнейшей работы"], "raw_text": "complete", "content_hash": "sha256:" + "a" * 64}],
            [{"node_id": "node-1", "source_path": "Хоггвартс/Устройство Хогвартса.md", "heading_path": ["7. Открытые вопросы и направления дальнейшей работы"], "raw_text": "complete", "content_hash": "sha256:" + "a" * 64}],
            "omitted_too_large",
            "W1 search projection does not expose included content",
        ),
    ],
)
def test_semantic_acceptance_rejects_missing_or_truncated_projection(
    included, projected, content_status, expected
) -> None:
    verify = _RUNNER_NAMESPACE["require_expected_search_content"]
    heading = "7. Открытые вопросы и направления дальнейшей работы"
    complete = "#### 7.1. One\n- first\n- second\n"
    candidate = SimpleNamespace(
        node_id="node-1",
        source_path="Хоггвартс/Устройство Хогвартса.md",
        heading_path=(heading,),
        raw_text=complete,
        content_hash="sha256:" + "a" * 64,
    )

    with pytest.raises(PilotFailure, match=expected):
        verify(
            "synthetic-register",
            candidate,
            included,
            projected,
            content_status,
            expected_heading=heading,
            expected_bullet_count=2,
            expected_subheadings=("7.1. One",),
        )


def test_semantic_acceptance_rejects_a_same_count_but_substituted_task_list() -> None:
    verify = _RUNNER_NAMESPACE["require_expected_search_content"]
    heading = "7. Открытые вопросы и направления дальнейшей работы"
    actual = "#### 7.1. One\n- first task\n- duplicated task\n"
    candidate = SimpleNamespace(
        node_id="node-1",
        source_path="Хоггвартс/Устройство Хогвартса.md",
        heading_path=(heading,),
        raw_text=actual,
        content_hash="sha256:" + "a" * 64,
    )
    item = {
        "node_id": candidate.node_id,
        "source_path": candidate.source_path,
        "heading_path": [heading],
        "raw_text": actual,
        "content_hash": candidate.content_hash,
    }

    with pytest.raises(PilotFailure, match="task list differs from the pinned expected list"):
        verify(
            "synthetic-register",
            candidate,
            [item],
            [dict(item)],
            "included",
            expected_heading=heading,
            expected_bullet_count=2,
            expected_bullets=("- first task", "- second task"),
            expected_subheadings=("7.1. One",),
        )



@pytest.mark.parametrize(
    "hidden_markup",
    [
        "<script>hidden-evidence-token</script>",
        "<style>hidden-evidence-token { display: none; }</style>",
        "<!-- hidden-evidence-token -->",
        " ```text\nhidden-evidence-token\n```",
        "[visible label](https://example.test/hidden-evidence-token)",
    ],
    ids=("script", "style", "comment", "fenced-code", "link-destination"),
)
def test_find_candidate_uses_visible_semantic_projection_for_expected_terms(hidden_markup):
    find = _RUNNER_NAMESPACE["find_candidate"]
    candidate = SimpleNamespace(
        source_path="source/note.md",
        heading_path=("Expected heading",),
        raw_text=hidden_markup,
    )
    result = SimpleNamespace(batch=SimpleNamespace(candidates=[candidate]))

    with pytest.raises(PilotFailure, match="expected path and heading and semantic content not retrieved"):
        find(
            result,
            "source/note.md",
            expected_heading="Expected heading",
            expected_content_terms=("hidden-evidence-token",),
        )


@pytest.mark.parametrize(
    "hidden_tag",
    [
        "head", "iframe", "noframes", "noscript", "pre",
        "script", "style", "template", "textarea", "title",
    ],
)
def test_markdown_structural_inventories_ignore_hidden_raw_html(hidden_tag):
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

    assert "Visible heading" in heading_inventory(raw_text)
    assert "Hidden subheading" not in heading_inventory(raw_text)
    assert bullet_inventory(raw_text) == ("- [ ] visible task",)


def test_require_expected_search_content_rejects_hidden_structure_and_terms():
    require = _RUNNER_NAMESPACE["require_expected_search_content"]
    raw_text = (
        "Visible summary.\n"
        "<script>\n"
        "## Hidden subheading\n"
        "- [ ] hidden task\n"
        "hidden-evidence-token\n"
        "</script>\n"
        "- [ ] visible task"
    )
    digest = _RUNNER_NAMESPACE["sha256_text"](raw_text)
    candidate = SimpleNamespace(
        node_id="selected-node",
        source_path="source/note.md",
        heading_path=("Expected heading",),
        raw_text=raw_text,
        content_hash=digest,
    )
    b1_item = {
        "node_id": candidate.node_id,
        "source_path": candidate.source_path,
        "heading_path": list(candidate.heading_path),
        "raw_text": raw_text,
        "content_hash": digest,
    }
    w1_item = dict(b1_item)
    common = ("semantic-hidden-structure", candidate, [b1_item], [w1_item], "included")

    with pytest.raises(PilotFailure, match="omitted expected subheading Hidden subheading"):
        require(*common, expected_subheadings=("Hidden subheading",))
    with pytest.raises(PilotFailure, match="exposes 1 task bullets; expected 2"):
        require(*common, expected_bullet_count=2)
    with pytest.raises(PilotFailure, match="omitted expected semantic content"):
        require(*common, expected_content_terms=("hidden-evidence-token",))


def test_structured_task_marker_filters_ignore_hidden_and_fenced_markers():
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    items = [{
        "source_path": "source/tasks.md",
        "raw_text": (
            "<script>\n- [ ] hidden task\n</script>\n"
            "```text\nTODO: hidden task\n```\n"
            "<!-- - [ ] hidden comment -->\n"
            "- ordinary visible text"
        ),
    }]

    with pytest.raises(PilotFailure, match="does not contain a requested literal task marker"):
        verify("visible-task-filter", items, literal_line_markers=("- [ ] ", "TODO:"))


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


def test_closed_details_exposes_only_its_summary_to_semantic_and_structural_checks():
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    headings = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullets = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = (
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
    assert "Hidden details heading" not in headings(raw_text)
    assert headings(raw_text) == {"Visible heading"}
    assert bullets(raw_text) == ("- [ ] Visible task",)


def test_multiline_html_comments_cannot_supply_or_promote_structural_evidence():
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    headings = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullets = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = (
        "<!--\n"
        "hidden-evidence-token\n"
        "## Hidden heading\n"
        "- [ ] Hidden task\n"
        "-->\n"
        "<!-- hidden prefix -->## Also hidden heading\n"
        "<!-- hidden prefix -->- [ ] Also hidden task\n"
        "## Visible heading\n"
        "- [ ] Visible task"
    )

    assert "hidden-evidence-token" not in project(raw_text).casefold()
    assert headings(raw_text) == {"Visible heading"}
    assert bullets(raw_text) == ("- [ ] Visible task",)


def test_inline_code_is_visible_semantically_but_not_counted_as_markdown_structure():
    project = _RUNNER_NAMESPACE["_visible_markdown_text_for_semantic_checks"]
    headings = _RUNNER_NAMESPACE["_markdown_heading_texts"]
    bullets = _RUNNER_NAMESPACE["_markdown_bullet_inventory"]
    raw_text = (
        "Visible `inline token` and `<script>literal code token</script>`.\n"
        "<code>## not a heading</code>\n"
        "<code>- [ ] not a task</code>\n"
        "## Visible heading\n"
        "- [ ] Visible task"
    )

    visible = project(raw_text).casefold()
    assert "inline token" in visible
    assert "literal code token" in visible
    assert headings(raw_text) == {"Visible heading"}
    assert bullets(raw_text) == ("- [ ] Visible task",)



def test_w1_filter_projection_exempts_required_context_but_checks_retrieval_candidates():
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    items = [
        {
            "source_path": "Projects/Parent.md",
            "raw_text": "Context without a task marker.",
            "inclusion_reason": "required_parent_context",
        },
        {
            "source_path": "Projects/Task.md",
            "raw_text": "## Tasks\n- [ ] requested task",
            "inclusion_reason": "retrieval_candidate",
        },
        {
            "source_path": "Projects/Dependency.md",
            "raw_text": "Required dependency without a task marker.",
            "inclusion_reason": "required_dependency",
        },
    ]

    assert verify(
        "required-context-filter",
        items,
        literal_line_markers=("- [ ] ",),
        allow_required_context=True,
    ) == 3


def test_w1_filter_projection_rejects_unknown_inclusion_reason_and_still_excludes_paths():
    verify = _RUNNER_NAMESPACE["verify_structured_search_filter_projection"]
    with pytest.raises(PilotFailure, match="unsupported inclusion reason"):
        verify(
            "unknown-inclusion-reason",
            [{
                "source_path": "Projects/Other.md",
                "raw_text": "No marker",
                "inclusion_reason": "unknown",
            }],
            literal_line_markers=("- [ ] ",),
            allow_required_context=True,
        )

    with pytest.raises(PilotFailure, match="explicitly excluded path"):
        verify(
            "required-context-exclusion",
            [{
                "source_path": "Projects/Parent.md",
                "raw_text": "Context without a marker",
                "inclusion_reason": "required_parent_context",
            }],
            excluded_paths=("Projects/Parent.md",),
            literal_line_markers=("- [ ] ",),
            allow_required_context=True,
        )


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
