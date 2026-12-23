from __future__ import annotations

import hashlib
import json

import pytest

from sfra_context_builder.validation import ContractValidationError, validate_context_pack
from conftest import make_batch, make_candidate, make_request


def test_happy_path_includes_exact_raw_text_and_marks_untrusted(builder):
    text = "Исходный фрагмент без изменений 🪄"
    pack = builder.build(make_request(), make_batch(make_candidate("n1", text)))
    assert pack["status"] == "complete"
    assert pack["Included"][0]["raw_text"] == text
    assert pack["Included"][0]["content_hash"] == "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    assert pack["Included"][0]["trust_label"] == "untrusted_source_data"
    assert pack["Included"][0]["inclusion_reason"] == "retrieval_candidate"
    validate_context_pack(pack)


def test_budget_counts_included_and_provenance_but_not_coverage(builder):
    from sfra_context_builder import ContextBuilder

    class Utf8ByteCounter:
        def count(self, text):
            return len(text.encode("utf-8"))

        def metadata(self):
            return {
                "name": "utf8-byte-test-counter",
                "version": "1",
                "encoding": "utf8-bytes",
                "exact_for_encoding": True,
                "exact_for_client_model": False,
            }

    counter = Utf8ByteCounter()
    local_builder = ContextBuilder(counter)
    focus_ids = [f"aspect_{index:03d}" for index in range(80)]
    candidate = make_candidate(
        "n1", "source material", matched_focus_ids=focus_ids
    )

    focus = [
        {"id": aspect_id, "label": f"Long focus aspect label {index}"}
        for index, aspect_id in enumerate(focus_ids)
    ]
    baseline = local_builder.build(
        make_request(budget_tokens=100_000, focus=focus),
        make_batch(candidate),
    )
    included_wire = json.dumps(
        {"Included": baseline["Included"]},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )
    budget = counter.count(included_wire)
    assert baseline["Statistics"]["tokens_used"] == budget

    pack = local_builder.build(
        make_request(budget_tokens=budget, focus=focus),
        make_batch(candidate),
    )

    assert [item["node_id"] for item in pack["Included"]] == ["n1"]
    assert pack["Statistics"]["tokens_used"] == budget
    assert pack["Statistics"]["response_tokens_estimated"] > budget
    assert len(pack["Coverage"]) == 80
    assert not any(
        item["code"] == "coverage_metadata_exceeds_budget"
        for item in pack["Diagnostics"]
    )


def test_bad_content_hash_is_rejected_not_deferred(builder):
    bad = make_candidate("bad", "true text", content_hash="sha256:" + "0" * 64)
    pack = builder.build(make_request(), make_batch(bad))
    assert pack["status"] == "integrity_warning"
    assert pack["Included"] == []
    assert pack["Deferred"] == []
    assert pack["Statistics"]["rejected_count"] == 1
    assert pack["Diagnostics"][0]["code"] == "content_hash_mismatch"


def test_identical_node_version_is_deduplicated_and_signals_merged(builder):
    first = make_candidate("n1", "same", match_reasons=["heading_exact"])
    second = make_candidate("n1", "same", match_reasons=["body_morphology"], signals={"heading_match": True})
    pack = builder.build(make_request(), make_batch(first, second))
    assert pack["Statistics"]["retrieved_count"] == 2
    assert pack["Statistics"]["included_count"] == 1
    assert pack["Included"][0]["signals"]["heading_match"] is True


def test_conflicting_versions_for_same_node_are_not_arbitrated(builder):
    first = make_candidate("n1", "version one")
    second = make_candidate("n1", "version two")
    pack = builder.build(make_request(), make_batch(first, second))
    assert pack["status"] == "integrity_warning"
    assert pack["Included"] == []
    assert pack["Deferred"] == []
    assert any(item["code"] == "version_conflict" for item in pack["Diagnostics"])


def test_required_singleton_is_processed_before_normal_candidates(builder):
    normal = make_candidate("normal", "normal", relevance={"tier": 1, "bm25": -10})
    required = make_candidate("required", "mandatory", preservation="required", relevance={"tier": 6, "bm25": 20})
    pack = builder.build(make_request(), make_batch(normal, required))
    assert [item["node_id"] for item in pack["Included"]] == ["required", "normal"]


def test_required_group_is_atomic_under_budget(builder):
    a = make_candidate("A", "one two three four", preservation="required", required_with=["B"])
    b = make_candidate("B", "five six seven eight")
    pack = builder.build(make_request(budget_tokens=1), make_batch(a, b))
    assert pack["Included"] == []
    assert {item["node_id"] for item in pack["Deferred"]} == {"A", "B"}
    assert all(item["reason"] == "required_group_budget_limit" for item in pack["Deferred"])
    assert pack["status"] == "budget_limited"


def test_unresolved_required_dependency_is_partial_not_budget_limited(builder):
    a = make_candidate("A", "A", preservation="required", required_with=["M"])
    pack = builder.build(make_request(), make_batch(a))
    assert pack["status"] == "partial"
    assert pack["Deferred"][0]["reason"] == "unresolved_required_dependency"
    assert pack["Statistics"]["coverage_available_ratio"] is None


def test_known_node_with_unresolved_required_with_dependency_is_partial(builder):
    a = make_candidate("A", "known A", required_with=["M"])
    request = make_request(
        known=[{"node_id": "A", "content_hash": a["content_hash"]}]
    )

    pack = builder.build(request, make_batch(a))

    assert pack["status"] == "partial"
    assert pack["Included"] == []
    assert [item["node_id"] for item in pack["Known"]] == ["A"]
    assert pack["Deferred"] == []
    diagnostic = next(
        item for item in pack["Diagnostics"]
        if item["code"] == "unresolved_required_dependency"
    )
    assert diagnostic["details"]["unresolved_dependency_ids"] == ["M"]


def test_known_node_with_unresolved_parent_context_is_partial(builder):
    a = make_candidate(
        "A", "known A", parent_node_id="M", parent_context_required=True
    )
    request = make_request(
        known=[{"node_id": "A", "content_hash": a["content_hash"]}]
    )

    pack = builder.build(request, make_batch(a))

    assert pack["status"] == "partial"
    assert pack["Included"] == []
    assert [item["node_id"] for item in pack["Known"]] == ["A"]
    assert pack["Deferred"] == []
    diagnostic = next(
        item for item in pack["Diagnostics"]
        if item["code"] == "unresolved_required_dependency"
    )
    assert diagnostic["details"]["unresolved_dependency_ids"] == ["M"]


def test_focus_known_only_counts_available_but_not_included(builder):
    candidate = make_candidate("n1", "голос героя", matched_focus_ids=["voice"])
    known = [{"node_id": "n1", "content_hash": candidate["content_hash"]}]
    request = make_request(
        known=known,
        focus=[{"id": "voice", "label": "Голос", "match_mode": "any"}],
    )
    pack = builder.build(request, make_batch(candidate))
    assert pack["Coverage"][0]["status"] == "found"
    assert pack["Coverage"][0]["included_node_ids"] == []
    assert pack["Coverage"][0]["known_node_ids"] == ["n1"]
    assert pack["Statistics"]["coverage_available_ratio"] == 1.0
    assert pack["Statistics"]["coverage_included_ratio"] == 0.0


def test_focus_any_and_all_use_exact_categories_only(builder):
    candidate = make_candidate(
        "n1", "модель населения",
        matched_entities=["Магическое население"],
        matched_facets=[],
    )
    any_request = make_request(focus=[{
        "id": "a", "label": "Население", "entities": ["Магическое население"],
        "facets": ["DEMOGRAPHY"], "match_mode": "any"
    }])
    all_request = make_request(focus=[{
        "id": "a", "label": "Население", "entities": ["Магическое население"],
        "facets": ["DEMOGRAPHY"], "match_mode": "all"
    }])
    assert builder.build(any_request, make_batch(candidate))["Coverage"][0]["status"] == "found"
    assert builder.build(all_request, make_batch(candidate))["Coverage"][0]["status"] == "not_found_in_retrieval"


def test_deduplication_preserves_overlap_metadata_from_all_hits(builder):
    first = make_candidate(
        "a", "same source", source_path="one/Shared.md",
        overlap_group_id=None, zone=None, has_author_notes=None,
    )
    second = make_candidate(
        "a", "same source", source_path="one/Shared.md",
        overlap_group_id="shared-model", zone="персонажи", has_author_notes=True,
    )
    parallel = make_candidate(
        "b", "parallel source", source_path="two/Shared.md",
        overlap_group_id="shared-model",
    )
    pack = builder.build(make_request(), make_batch(first, second, parallel))
    assert pack["Statistics"]["included_count"] == 2
    group = next(
        item for item in pack["Parallel Sources"]
        if item["relation"] == "adapter_overlap_group"
    )
    assert {source["node_id"] for source in group["sources"]} == {"a", "b"}
    included_a = next(item for item in pack["Included"] if item["node_id"] == "a")
    assert included_a["zone"] == "персонажи"
    assert included_a["has_author_notes"] is True


def test_terms_are_nfc_casefold_exact_not_morphological(builder):
    exact = make_candidate("n1", "СтИль РЕЧИ персонажа")
    miss = make_candidate("n2", "стилистика речи персонажа")
    request = make_request(focus=[{
        "id": "voice", "label": "Voice", "terms": ["стиль речи"]
    }])
    pack = builder.build(request, make_batch(exact, miss))
    assert pack["Coverage"][0]["included_node_ids"] == ["n1"]
    assert {item["node_id"] for item in pack["Included"]} == {"n1", "n2"}
    assert "n2" not in pack["Coverage"][0]["included_node_ids"]


def test_two_same_basename_sources_remain_separate(builder):
    a = make_candidate("a", "демография A", source_path="иное/Демография.md")
    b = make_candidate("b", "демография B", source_path="разобрать/Демография.md")
    pack = builder.build(make_request(), make_batch(a, b))
    assert len(pack["Included"]) == 2
    assert len(pack["Parallel Sources"]) == 1
    assert pack["Parallel Sources"][0]["kept_separate"] is True
    assert {item["source_path"] for item in pack["Parallel Sources"][0]["sources"]} == {
        "иное/Демография.md", "разобрать/Демография.md"
    }


def test_incomplete_search_is_partial_and_not_found_is_scoped(builder):
    request = make_request(focus=[{"id": "x", "label": "Not here"}])
    pack = builder.build(request, make_batch(complete=False),)
    assert pack["status"] == "partial"
    assert pack["Coverage"][0]["status"] == "not_found_in_retrieval"
    assert "SearchBatch.complete=false" in pack["Coverage"][0]["diagnostic_note"]


def test_known_old_version_creates_version_change_and_includes_current(builder):
    current = make_candidate("n1", "current text")
    old_hash = "sha256:" + "f" * 64
    request = make_request(known=[{"node_id": "n1", "content_hash": old_hash}])
    pack = builder.build(request, make_batch(current))
    assert pack["Version Changes"] == [{
        "node_id": "n1",
        "known_hash": old_hash,
        "current_hash": current["content_hash"],
        "action": "deliver_current_version_if_budget_allows",
    }]
    assert pack["Included"][0]["raw_text"] == "current text"


def test_status_budget_limited_precedes_incomplete_search(builder):
    a = make_candidate("n1", "too many words here")
    pack = builder.build(make_request(budget_tokens=1), make_batch(a, complete=False))
    assert pack["status"] == "budget_limited"


def test_parallel_overlap_group_is_neutral(builder):
    a = make_candidate("a", "a", overlap_group_id="g")
    b = make_candidate("b", "b", overlap_group_id="g")
    pack = builder.build(make_request(), make_batch(a, b))
    group = next(item for item in pack["Parallel Sources"] if item["relation"] == "adapter_overlap_group")
    assert "потенциальное пересечение" in group["description"]
    assert group["kept_separate"] is True


def test_e2_tier_and_bm25_sort_ascending(builder):
    low_priority = make_candidate("tier4", "tier four", relevance={"tier": 4, "bm25": -100})
    stronger = make_candidate("tier2", "tier two", relevance={"tier": 2, "bm25": 10})
    best_bm25 = make_candidate("tier2b", "tier two best", relevance={"tier": 2, "bm25": -2})
    pack = builder.build(make_request(), make_batch(low_priority, stronger, best_bm25))
    assert [item["node_id"] for item in pack["Included"]] == ["tier2b", "tier2", "tier4"]




def test_focused_structural_group_precedes_ordinary_candidates_under_budget(builder):
    focused_a = make_candidate(
        "focused_a",
        "Роль короны оставалась церемониальной.",
        relevance={"tier": 4, "bm25": 0.0},
        match_reasons=["exact_number:1944", "focused_structural_group"],
    )
    focused_b = make_candidate(
        "focused_b",
        "Дамблдор получил исполнительные полномочия.",
        relevance={"tier": 4, "bm25": 0.0},
        match_reasons=["exact_number:1944", "focused_structural_group"],
    )
    broad_root = make_candidate(
        "broad_root",
        "Общий документ содержит реформу и распределение полномочий.",
        relevance={"tier": 4, "bm25": -7.9},
        match_reasons=["broad_document_fallback"],
    )
    stronger_ordinary = make_candidate(
        "stronger_ordinary",
        "Отдельная заметка имеет сильное лексическое совпадение.",
        relevance={"tier": 2, "bm25": -100.0},
        match_reasons=["fts_exact_tokens"],
    )

    focused_only = builder.build(
        make_request(budget_tokens=100_000),
        make_batch(focused_a, focused_b),
    )
    focused_budget = focused_only["Statistics"]["tokens_used"]
    assert focused_budget > 0

    pack = builder.build(
        make_request(budget_tokens=focused_budget),
        make_batch(broad_root, stronger_ordinary, focused_a, focused_b),
    )

    assert [item["node_id"] for item in pack["Included"]] == ["focused_a", "focused_b"]
    assert {item["node_id"] for item in pack["Deferred"]} == {
        "broad_root",
        "stronger_ordinary",
    }
    assert pack["status"] == "budget_limited"


def test_focused_structural_group_keeps_e2_order_within_group(builder):
    first = make_candidate(
        "focused_first",
        "Первый структурный фрагмент.",
        relevance={"tier": 4, "bm25": -2.0},
        match_reasons=["focused_structural_group"],
    )
    second = make_candidate(
        "focused_second",
        "Второй структурный фрагмент.",
        relevance={"tier": 4, "bm25": -1.0},
        match_reasons=["focused_structural_group"],
    )
    ordinary = make_candidate(
        "ordinary",
        "Обычный результат.",
        relevance={"tier": 2, "bm25": -100.0},
    )

    pack = builder.build(make_request(), make_batch(ordinary, second, first))

    assert [item["node_id"] for item in pack["Included"]] == [
        "focused_first", "focused_second", "ordinary"
    ]


def test_fallback_score_ranks_ascending_when_direction_is_asc(builder):
    low = make_candidate("score_low", "lower score")
    high = make_candidate("score_high", "higher score")
    for candidate, score in ((low, 0.1), (high, 0.9)):
        candidate.pop("relevance")
        candidate["score"] = score
        candidate["score_direction"] = "asc"

    pack = builder.build(make_request(), make_batch(high, low))

    assert [item["node_id"] for item in pack["Included"]] == [
        "score_low", "score_high"
    ]


def test_fallback_score_ranks_descending_when_direction_is_desc(builder):
    low = make_candidate("score_low", "lower score")
    high = make_candidate("score_high", "higher score")
    for candidate, score in ((low, 0.1), (high, 0.9)):
        candidate.pop("relevance")
        candidate["score"] = score
        candidate["score_direction"] = "desc"

    pack = builder.build(make_request(), make_batch(low, high))

    assert [item["node_id"] for item in pack["Included"]] == [
        "score_high", "score_low"
    ]


def test_truncated_flag_prevents_claiming_complete_search(builder):
    request = make_request(focus=[{"id": "missing", "label": "Not found"}])
    pack = builder.build(
        request,
        {"complete": True, "truncated_by_limit": True, "inspected_count": 0, "candidates": []},
    )
    assert pack["search_complete"] is False
    assert pack["status"] == "partial"
    assert "SearchBatch.complete=false" in pack["Coverage"][0]["diagnostic_note"]


def test_context_builder_preserves_v2_snapshot_identity_for_dependency_resolution(builder):
    class V2SnapshotIdentity:
        snapshot_id = "cloud-snapshot:v2:" + "b" * 64

    class Resolver:
        def __init__(self):
            self.seen_snapshot = None
            self.calls = []

        def resolve_node(self, node_id, snapshot):
            self.seen_snapshot = snapshot
            self.calls.append(node_id)
            return make_candidate("B", "node B") if node_id == "B" else None

    snapshot = V2SnapshotIdentity()
    resolver = Resolver()
    parent = make_candidate("A", "node A", required_with=["B"])

    pack = builder.build(
        make_request(),
        make_batch(parent),
        dependency_resolver=resolver,
        snapshot=snapshot,
    )

    assert resolver.seen_snapshot is snapshot
    assert resolver.seen_snapshot.snapshot_id == snapshot.snapshot_id
    assert resolver.calls == ["B"]
    assert {item["node_id"] for item in pack["Included"]} == {"A", "B"}


def test_builder_applies_excluded_paths_and_literal_markers_before_inclusion(builder):
    excluded = make_candidate(
        "excluded", "- [ ] must never be included",
        source_path="Хогвартс/Устройство Хогвартса.md",
    )
    semantic_near_match = make_candidate(
        "near", "Определить, уточнить и разработать правила.",
        source_path="tasks/near.md",
    )
    exact_match = make_candidate(
        "match", "Обычный текст.\n  - [X] Исправить фильтрацию.",
        source_path="tasks/match.md",
    )
    pack = builder.build(
        make_request(
            excluded_paths=("Хогвартс/Устройство Хогвартса.md",),
            literal_line_markers=("- [ ] ", "- [X] "),
        ),
        make_batch(excluded, semantic_near_match, exact_match),
    )
    assert [item["node_id"] for item in pack["Included"]] == ["match"]
    assert pack["search_complete"] is False
    assert pack["status"] == "partial"
    assert pack["Statistics"]["rejected_count"] == 2
    assert {item["code"] for item in pack["Diagnostics"]} >= {
        "excluded_source_path", "literal_task_marker_not_found",
        "strict_source_filters_require_exhaustive_scan",
    }


def test_builder_applies_task_markers_to_retrieval_but_keeps_required_context(builder):
    class Snapshot:
        snapshot_id = "synthetic-filter-snapshot"

    class Resolver:
        def resolve_node(self, node_id, snapshot):
            assert node_id == "dependency"
            assert snapshot.snapshot_id == "synthetic-filter-snapshot"
            return make_candidate(
                "dependency",
                "Required explanatory context without a task marker.",
                source_path="tasks/dependency.md",
            )

    parent = make_candidate(
        "parent",
        "- [ ] include only with required dependency",
        source_path="tasks/parent.md",
        required_with=["dependency"],
    )
    pack = builder.build(
        make_request(literal_line_markers=("- [ ] ",)),
        make_batch(parent),
        dependency_resolver=Resolver(),
        snapshot=Snapshot(),
    )

    included = {item["node_id"]: item for item in pack["Included"]}
    assert set(included) == {"parent", "dependency"}
    assert included["parent"]["inclusion_reason"] == "retrieval_candidate"
    assert included["dependency"]["inclusion_reason"] == "required_dependency"
    # Literal marker filters do not prove an exhaustive source scan. The pack
    # must stay partial even though the required dependency was preserved.
    assert pack["search_complete"] is False
    assert pack["status"] == "partial"
    diagnostic_codes = {item["code"] for item in pack["Diagnostics"]}
    assert "strict_source_filters_require_exhaustive_scan" in diagnostic_codes
    assert "dependency_candidate_filtered_by_request" not in diagnostic_codes


def test_builder_still_excludes_required_context_outside_allowlisted_paths(builder):
    class Snapshot:
        snapshot_id = "synthetic-filter-snapshot"

    class Resolver:
        def resolve_node(self, node_id, snapshot):
            assert node_id == "dependency"
            assert snapshot.snapshot_id == "synthetic-filter-snapshot"
            return make_candidate(
                "dependency",
                "- [ ] this dependency has a task marker but its path is excluded",
                source_path="tasks/excluded-dependency.md",
            )

    parent = make_candidate(
        "parent",
        "- [ ] include only with required dependency",
        source_path="tasks/parent.md",
        required_with=["dependency"],
    )
    pack = builder.build(
        make_request(
            literal_line_markers=("- [ ] ",),
            excluded_paths=("tasks/excluded-dependency.md",),
        ),
        make_batch(parent),
        dependency_resolver=Resolver(),
        snapshot=Snapshot(),
    )

    assert pack["Included"] == []
    assert pack["status"] == "partial"
    assert any(
        item["code"] == "dependency_candidate_filtered_by_request"
        for item in pack["Diagnostics"]
    )
    assert any(
        item["reason"] == "unresolved_required_dependency"
        for item in pack["Deferred"]
    )


@pytest.mark.parametrize(
    "surface",
    ["Included", "Deferred", "Parallel Sources"],
)
@pytest.mark.parametrize(
    "source_path",
    [
        "../outside.md",
        "/absolute.md",
        "C:outside.md",
        "C:/outside.md",
        "folder\\outside.md",
        "folder//note.md",
        "./note.md",
        " folder/note.md",
        "folder/note.md ",
        "folder/\x7f.md",
        "x" * 4097,
        "\ud800/note.md",
    ],
)
def test_context_pack_rejects_noncanonical_provenance_paths(
    builder,
    surface,
    source_path,
):
    if surface == "Included":
        pack = builder.build(make_request(), make_batch(make_candidate("n1", "text")))
        target = pack["Included"][0]
    elif surface == "Deferred":
        required = make_candidate(
            "A", "one two three four", preservation="required", required_with=["B"]
        )
        dependency = make_candidate("B", "five six seven eight")
        pack = builder.build(
            make_request(budget_tokens=1),
            make_batch(required, dependency),
        )
        target = pack["Deferred"][0]
    else:
        first = make_candidate("a", "source A", source_path="one/Shared.md")
        second = make_candidate("b", "source B", source_path="two/Shared.md")
        pack = builder.build(make_request(), make_batch(first, second))
        target = pack["Parallel Sources"][0]["sources"][0]

    target["source_path"] = source_path
    with pytest.raises(
        ContractValidationError,
        match="canonical relative POSIX source path",
    ):
        validate_context_pack(pack)


@pytest.mark.parametrize(
    "surface",
    ["Included", "Deferred", "Parallel Sources"],
)
@pytest.mark.parametrize("source_path", ["1:notes.md", "_:notes.md", "é:notes.md"])
def test_context_pack_accepts_canonical_non_drive_colon_paths(
    builder,
    surface,
    source_path,
):
    if surface == "Included":
        pack = builder.build(make_request(), make_batch(make_candidate("n1", "text")))
        target = pack["Included"][0]
    elif surface == "Deferred":
        required = make_candidate(
            "A", "one two three four", preservation="required", required_with=["B"]
        )
        dependency = make_candidate("B", "five six seven eight")
        pack = builder.build(
            make_request(budget_tokens=1),
            make_batch(required, dependency),
        )
        target = pack["Deferred"][0]
    else:
        first = make_candidate("a", "source A", source_path="one/Shared.md")
        second = make_candidate("b", "source B", source_path="two/Shared.md")
        pack = builder.build(make_request(), make_batch(first, second))
        target = pack["Parallel Sources"][0]["sources"][0]

    target["source_path"] = source_path
    validate_context_pack(pack)
