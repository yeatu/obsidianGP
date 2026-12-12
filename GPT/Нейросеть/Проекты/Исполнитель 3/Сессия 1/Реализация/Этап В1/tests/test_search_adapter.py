from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from sfra_context_builder.models import SearchRequest, SnapshotRef
from sfra_context_integrations.search_adapter import SearchAdapterError
from tests.fixtures.consumer_seams import make_test_search_adapter
from tests.fixtures.pinned_snapshot import make_test_pinned_snapshot


_DEFAULT_RAW = "Текст исходного узла.\r\nВторая строка."


def _hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _request(**overrides):
    values = {
        "query": "реанимация", "task": None, "budget_tokens": 1500,
        "entities": (), "facets": (), "zones": (), "known": (), "focus": (),
    }
    values.update(overrides)
    return SearchRequest(**values)


def _snapshot():
    return SnapshotRef("a" * 40, "b" * 40, "sha256:" + "c" * 64)


def _pinned(tmp_path=None):
    root = Path(tmp_path or ".").resolve()
    return make_test_pinned_snapshot(
        ref=_snapshot(),
        sidecar_root=root,
        database_path=root / "state" / "structure.sqlite3",
        manifest_path=root / "state" / "manifest.json",
        vault_git_root=root,
        vault_root=root / "ГП",
        manifest={"source_commit": "a" * 40},
    )


def _hit(raw_text: str = _DEFAULT_RAW) -> dict:
    return {
        "node_id": "node_123",
        "source_path": "правила/реанимация.md",
        "node_type": "paragraph",
        "parent_node_id": "node_parent",
        "heading_path": ["Правила"],
        "line_start": 10,
        "line_end": 11,
        "raw_text": raw_text,
        "content_hash": _hash(raw_text),
        "excerpt": "короткая поисковая подсказка",
        "match_type": "exact_heading",
        "match_reasons": ["heading_terms", "e2_reason_not_mapped"],
        "relevance": {"tier": 3, "bm25": -4.25},
        "entities": ["entity_01"],
        "matched_aliases": ["Реанимация"],
        "index_generation": 999,
        "document_hash": "sha256:" + "d" * 64,
    }


def _source(hit: dict, raw_text: str | None = None, *, status="ok", metadata=None):
    if status != "ok":
        return {"status": status, "node": None}
    exact_text = _DEFAULT_RAW if raw_text is None else raw_text
    return {
        "status": "ok",
        "node": {
            "node_id": hit["node_id"],
            "content_hash": hit["content_hash"],
            "source_path": hit["source_path"],
            "node_type": hit["node_type"],
            "parent_node_id": hit["parent_node_id"],
            "heading_path": hit["heading_path"],
            "line_start": hit["line_start"],
            "line_end": hit["line_end"],
            "raw_text": exact_text,
            "index_generation": 7,
            "document_hash": hit["document_hash"],
            "metadata": metadata if metadata is not None else {
                "preservation": "required",
                "required_with": ["node_sibling"],
                "parent_context_required": True,
                "has_author_notes": False,
            },
        },
    }


class FakeSourceReader:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def read_node(self, node_id, expected_hash, snapshot):
        self.calls.append((node_id, expected_hash, snapshot))
        if callable(self.responses):
            return self.responses(node_id, expected_hash, snapshot)
        return self.responses


def _engine(hits, *, status="ok"):
    def call(source_database, query, *, entities, limit, entity_config):
        assert query == "реанимация"
        assert tuple(entities) == ()
        assert entity_config is None
        return {
            "runtime": "one-shot-memory",
            "search": {
                "status": status,
                "results": [] if status == "not_found_in_retrieval" else hits,
            },
        }
    return call


def test_adapter_uses_e1_exact_text_and_preserves_e2_rank_and_metadata():
    original = "Точный исходный узел.\r\nБез нормализации."
    hit = _hit(original)
    reader = FakeSourceReader(_source(hit, original))
    adapter = make_test_search_adapter(_pinned(), reader, search_call=_engine([hit]), search_limit=10)

    result = adapter.search(_request())

    assert result.engine_status == "ok"
    assert result.batch.complete is True
    assert len(result.batch.candidates) == 1
    candidate = result.batch.candidates[0]
    assert candidate.raw_text == original
    assert candidate.signals["match_excerpt"] == hit["excerpt"]
    assert candidate.raw_text != candidate.signals["match_excerpt"]
    assert candidate.relevance_tier == 3
    assert candidate.relevance_bm25 == -4.25
    assert candidate.score is None
    assert candidate.score_direction is None
    assert candidate.match_type == "exact_heading"
    assert candidate.unmapped_match_reasons == ("heading_terms", "e2_reason_not_mapped")
    assert candidate.match_reasons == ()
    assert candidate.index_generation == 7
    assert candidate.index_generation != hit["index_generation"]
    assert candidate.preservation == "required"
    assert candidate.required_with == ("node_sibling",)
    assert candidate.parent_context_required is True
    assert reader.calls == [("node_123", hit["content_hash"], _snapshot())]


def test_adapter_maps_empty_retrieval_to_empty_complete_batch():
    reader = FakeSourceReader({"status": "not_found_in_retrieval", "node": None})
    adapter = make_test_search_adapter(
        _pinned(), reader,
        search_call=_engine([], status="not_found_in_retrieval"),
        search_limit=10,
    )
    result = adapter.search(_request())
    assert result.batch.complete is True
    assert result.batch.inspected_count == 0
    assert result.batch.candidates == ()
    assert result.diagnostics == ()


def test_adapter_does_not_turn_engine_error_into_empty_search():
    def fail(*args, **kwargs):
        raise OSError("sidecar unavailable")
    adapter = make_test_search_adapter(_pinned(), FakeSourceReader({}), search_call=fail)
    with pytest.raises(SearchAdapterError) as error:
        adapter.search(_request())
    assert error.value.code == "e2_search_failed"


def test_adapter_marks_limit_sized_result_as_truncated():
    hit = _hit()
    reader = FakeSourceReader(_source(hit))
    adapter = make_test_search_adapter(_pinned(), reader, search_call=_engine([hit, hit]), search_limit=2)
    result = adapter.search(_request())
    assert result.batch.complete is False
    assert result.batch.truncated_by_limit is True
    assert result.batch.inspected_count == 2


@pytest.mark.parametrize("status", ["stale_source", "ambiguous", "deleted", "not_found"])
def test_adapter_excludes_non_ok_source_status_and_marks_batch_incomplete(status):
    hit = _hit()
    reader = FakeSourceReader(_source(hit, status=status))
    adapter = make_test_search_adapter(_pinned(), reader, search_call=_engine([hit]))
    result = adapter.search(_request())
    assert result.batch.candidates == ()
    assert result.batch.complete is False
    assert result.diagnostics[0]["code"] == f"source_{status}"


def test_adapter_treats_source_integrity_error_as_error_diagnostic():
    hit = _hit()
    reader = FakeSourceReader(_source(hit, status="integrity_error"))
    adapter = make_test_search_adapter(_pinned(), reader, search_call=_engine([hit]))
    result = adapter.search(_request())
    assert result.batch.complete is False
    assert result.diagnostics[0]["severity"] == "error"


def test_adapter_rejects_locator_metadata_mismatch():
    hit = _hit()
    source = _source(hit)
    source["node"]["source_path"] = "другой/документ.md"
    adapter = make_test_search_adapter(_pinned(), FakeSourceReader(source), search_call=_engine([hit]))
    result = adapter.search(_request())
    assert result.batch.candidates == ()
    assert result.batch.complete is False
    assert result.diagnostics[0]["code"] == "search_source_metadata_mismatch"


def test_adapter_rejects_source_text_with_wrong_hash():
    hit = _hit("expected text")
    source = _source(hit, "different text")
    adapter = make_test_search_adapter(_pinned(), FakeSourceReader(source), search_call=_engine([hit]))
    result = adapter.search(_request())
    assert result.batch.candidates == ()
    assert result.diagnostics[0]["code"] == "source_content_hash_mismatch"
    assert result.diagnostics[0]["severity"] == "error"


def test_adapter_does_not_infer_facet_match_and_reports_missing_dependency_metadata():
    hit = _hit()
    source = _source(hit, metadata={})
    adapter = make_test_search_adapter(_pinned(), FakeSourceReader(source), search_call=_engine([hit]))
    result = adapter.search(_request(facets=("VOICE",)))
    assert result.batch.candidates[0].matched_facets == ()
    assert result.batch.candidates[0].preservation == "normal"
    assert result.diagnostics[0]["code"] == "facet_match_signal_unavailable"
    assert any(d["code"] == "dependency_policy_defaults_applied" for d in result.diagnostics)




@pytest.mark.parametrize(
    ("source_path", "heading_path", "line_start", "line_end"),
    [
        ("empty-root.md", [], 1, 0),
        ("rules/empty-section.md", ["Rules", "Empty section"], 4, 3),
    ],
)
def test_adapter_accepts_exact_empty_source_span_from_e2(
    source_path, heading_path, line_start, line_end
):
    hit = _hit("")
    hit.update({
        "source_path": source_path,
        "heading_path": heading_path,
        "line_start": line_start,
        "line_end": line_end,
    })
    reader = FakeSourceReader(_source(hit, ""))
    adapter = make_test_search_adapter(_pinned(), reader, search_call=_engine([hit]))

    result = adapter.search(_request())

    assert result.batch.complete is True
    assert len(result.batch.candidates) == 1
    candidate = result.batch.candidates[0]
    assert candidate.raw_text == ""
    assert candidate.line_start == line_start
    assert candidate.line_end == line_end
    assert reader.calls == [("node_123", _hash(""), _snapshot())]


@pytest.mark.parametrize(
    ("line_start", "line_end", "raw_text"),
    [
        (5, 3, ""),
        (5, 4, "not empty"),
        (5, 5, ""),
        (5, 4, None),
    ],
)
def test_adapter_rejects_malformed_or_inverted_empty_source_spans(
    line_start, line_end, raw_text
):
    hit = _hit("ordinary text")
    hit["line_start"] = line_start
    hit["line_end"] = line_end
    if raw_text is None:
        hit.pop("raw_text")
    else:
        hit["raw_text"] = raw_text
    adapter = make_test_search_adapter(
        _pinned(), FakeSourceReader({}), search_call=_engine([hit])
    )

    with pytest.raises(SearchAdapterError) as error:
        adapter.search(_request())

    assert error.value.code == "invalid_e2_response"


def test_zone_post_filter_is_exact_and_marks_result_incomplete():
    rules_hit = _hit()
    other_hit = dict(rules_hit)
    other_hit["node_id"] = "node_456"
    other_hit["source_path"] = "персонажи/реанимация.md"
    other_hit["content_hash"] = _hash("Другой текст")
    reader = FakeSourceReader(_source(rules_hit))
    adapter = make_test_search_adapter(_pinned(), reader, search_call=_engine([rules_hit, other_hit]))
    result = adapter.search(_request(zones=("правила",)))
    assert len(result.batch.candidates) == 1
    assert result.batch.candidates[0].zone == "правила"
    assert result.batch.complete is False
    assert any(d["code"] == "zone_post_filter_applied" for d in result.diagnostics)
    assert len(reader.calls) == 1


def test_adapter_applies_exact_excluded_path_before_e1_read():
    hit = _hit()
    hit["source_path"] = "Хогвартс/Устройство Хогвартса.md"
    reader = FakeSourceReader(_source(hit))
    adapter = make_test_search_adapter(_pinned(), reader, search_call=_engine([hit]), search_limit=10)
    result = adapter.search(_request(excluded_paths=("Хогвартс/Устройство Хогвартса.md",)))
    assert result.batch.candidates == ()
    assert result.batch.complete is False
    assert reader.calls == []
    diagnostic = next(item for item in result.diagnostics if item["code"] == "excluded_source_path_post_filter_applied")
    assert diagnostic["details"]["filtered_hit_count"] == 1


def test_adapter_requires_literal_task_line_in_verified_e1_text():
    semantic_hit = _hit()
    semantic_hit["node_id"] = "node_semantic"
    exact_hit = _hit()
    exact_hit["node_id"] = "node_exact"
    source_text = {
        "node_semantic": "Нужно определить и разработать правила.",
        "node_exact": "Параграф.\n- [x] Исправить буквальный фильтр.",
    }
    for hit in (semantic_hit, exact_hit):
        hit["raw_text"] = source_text[hit["node_id"]]
        hit["content_hash"] = _hash(hit["raw_text"])
    def read_node(node_id, expected_hash, snapshot):
        return _source(semantic_hit if node_id == "node_semantic" else exact_hit, source_text[node_id])
    adapter = make_test_search_adapter(
        _pinned(), FakeSourceReader(read_node),
        search_call=_engine([semantic_hit, exact_hit]), search_limit=10,
    )
    result = adapter.search(_request(literal_line_markers=("- [x] ",)))
    assert [item.node_id for item in result.batch.candidates] == ["node_exact"]
    assert result.batch.complete is False
    diagnostic = next(item for item in result.diagnostics if item["code"] == "literal_line_marker_post_filter_applied")
    assert diagnostic["details"]["checked_source_count"] == 2
    assert diagnostic["details"]["filtered_source_count"] == 1
