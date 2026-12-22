from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from sfra_search import SFRAIndex, ImportValidationError, calculate_content_hash
from sfra_search.normalize import (
    MAX_SEARCH_ENTITY_CHARS,
    MAX_SEARCH_ENTITY_NAMES,
    MAX_SEARCH_QUERY_CHARS,
    MAX_SEARCH_QUERY_TERMS,
    MAX_SEARCH_RESULTS,
)


def node(node_id: str, path: str, text: str, line: int = 1, heading=None):
    return {
        "node_id": node_id,
        "source_path": path,
        "node_type": "section",
        "parent_node_id": None,
        "heading_path": heading or [],
        "line_start": line,
        "line_end": line + max(0, text.count("\n")),
        "content_hash": calculate_content_hash(text),
        "raw_text": text,
    }


@pytest.fixture
def index(tmp_path):
    return SFRAIndex(tmp_path / "search.sqlite3")


def results(index, query):
    return index.search(query)["results"]


def test_database_and_fts5_creation(index):
    check = index.check()
    assert check["ok"] is True
    assert check["integrity"] == "ok"


def test_exact_russian_word_and_original_text_are_preserved(index):
    original = "Магами пользовались древние ритуалы; маг оставил запись."
    index.import_nodes([node("n1", "персонажи/Маг.md", original)])
    found = results(index, "маг")
    assert found
    assert found[0]["excerpt"] == original
    assert found[0]["node_id"] == "n1"
    assert found[0]["content_hash"] == calculate_content_hash(original)


def test_morphology_finds_case_forms(index):
    index.import_nodes([node("n1", "система магии/маг.md", "Заклинание усилено древними магами и магами-целителями.")])
    assert results(index, "маг")
    assert results(index, "мага")
    assert results(index, "маги")
    assert results(index, "магами")


def test_verb_morphology(index):
    index.import_nodes([node("n1", "персонажи/речь.md", "Они долго разговаривали возле кабинета.")])
    assert results(index, "говорить") or results(index, "говорили") or results(index, "разговаривали")


def test_composite_name_and_filename(index):
    index.import_nodes([node("n1", "персонажи/Генрих Фауст.md", "Генрих-Фауст внимательно слушал собеседника.")])
    assert results(index, "Генрих Фауст")
    assert results(index, "Генрих-Фауст")


def test_heading_search(index):
    index.import_nodes([node("n1", "персонажи/Генрих Фауст.md", "Он говорит спокойно.", heading=["Поведение", "Конфликтное поведение"])])
    assert results(index, "Конфликтное поведение")


@pytest.mark.parametrize("number", ["18 518", "18\u00a0518", "18\u202f518", "18518"])
def test_exact_number_formats(index, number):
    index.import_nodes([
        node("n1", "иное/Демография.md", "Магическое население: 18 518 человек."),
        node("n2", "разобрать/Демография.md", "Расчётное значение: 185180 человек."),
        node("n3", "другое/Население.md", "Суммарное значение: 118518 человек."),
    ])
    found = results(index, number)
    ids = {item["node_id"] for item in found}
    assert "n1" in ids
    assert "n2" not in ids
    assert "n3" not in ids


def test_rejects_content_hash_mismatch(index):
    bad = node("n1", "a.md", "текст")
    bad["content_hash"] = "sha256:" + "0" * 64
    with pytest.raises(ImportValidationError):
        index.import_nodes([bad])
    assert index.check()["active_nodes"] == 0


def test_import_is_idempotent_and_versions_are_retained(index):
    first = node("n1", "персонажи/Генрих Фауст.md", "Первая версия.")
    assert index.import_nodes([first])["versions_created"] == 1
    again = index.import_nodes([first])
    assert again["unchanged"] == 1
    assert again["versions_created"] == 0
    second = node("n1", "персонажи/Генрих Фауст.md", "Вторая версия.")
    assert index.import_nodes([second])["updated"] == 1
    assert index.get_node("n1")["raw_text"] == "Вторая версия."
    assert index.get_node("n1", first["content_hash"])["raw_text"] == "Первая версия."
    assert len(results(index, "Вторая")) == 1
    assert not results(index, "Первая")


def test_delta_does_not_delete_absent_nodes(index):
    a = node("a", "docs/A.md", "alpha")
    b = node("b", "docs/B.md", "beta")
    index.import_nodes([a, b])
    index.import_nodes([a], {"mode": "delta"})
    assert index.get_node("b") is not None


def test_replace_documents_deletes_only_missing_nodes_in_scope(index):
    a = node("a", "docs/A.md", "alpha")
    b = node("b", "docs/A.md", "beta")
    other = node("c", "other/A.md", "gamma")
    index.import_nodes([a, b, other])
    index.import_nodes([a], {"mode": "replace_documents", "replace_source_paths": ["docs/A.md"]})
    assert index.get_node("a") is not None
    assert index.get_node("b") is None
    assert index.get_node("c") is not None


def test_deleted_node_ids(index):
    index.import_nodes([node("a", "docs/A.md", "alpha")])
    index.import_nodes([], {"mode": "delta", "deleted_node_ids": ["a"]})
    assert index.get_node("a") is None
    assert not results(index, "alpha")


def test_parallel_same_basename_documents_remain_distinct(index):
    index.import_nodes([
        node("n1", "иное/Демография.md", "Соотношение магов и магглов."),
        node("n2", "разобрать/Демография.md", "Другая демографическая модель и расчёты."),
    ])
    found = results(index, "Демография")
    paths = {item["source_path"] for item in found}
    assert "иное/Демография.md" in paths
    assert "разобрать/Демография.md" in paths


def test_confirmed_alias_and_mentions(index):
    index.import_nodes([
        node("n1", "персонажи/Дафна.md", "Дафна пришла в зал."),
        node("n2", "сюжет/Сцена.md", "Дафна Гринграсс разговаривала с Генрихом."),
    ])
    index.create_entity("character_daphne", "Дафна Гринграсс", primary_source_path="персонажи/Дафна.md")
    index.add_alias_candidate("character_daphne", "Дафна")
    assert index.search_entity("Дафна")["results"] == []
    index.confirm_alias("character_daphne", "Дафна")
    found = index.search_entity("Дафна")
    assert found["ambiguous"] is False
    assert {r["node_id"] for r in found["results"]} == {"n1", "n2"}
    mentions = index.mentions_for_entity("character_daphne")
    assert {m["node_id"] for m in mentions} == {"n1", "n2"}


def test_ambiguous_alias_is_not_auto_merged(index):
    index.import_nodes([
        node("n1", "персонажи/Александр.md", "Александр Долохов приехал."),
        node("n2", "персонажи/Антонин.md", "Антонин Долохов прибыл позже."),
    ])
    index.create_entity("alexander_dolohov", "Александр Долохов")
    index.create_entity("antonin_dolohov", "Антонин Долохов")
    index.confirm_alias("alexander_dolohov", "Долохов")
    index.confirm_alias("antonin_dolohov", "Долохов")
    found = index.search_entity("Долохов")
    assert found["ambiguous"] is True
    assert set(found["entity_ids"]) == {"alexander_dolohov", "antonin_dolohov"}
    assert len(found["results"]) == 2


def test_rejected_alias_is_not_searchable(index):
    index.import_nodes([node("n1", "персонажи/Рэбекка.md", "Рэбекка Блэк ждала.")])
    index.create_entity("rebecca", "Рэбекка Блэк")
    index.add_alias_candidate("rebecca", "Рэбекка Блэе")
    index.reject_alias("rebecca", "Рэбекка Блэе")
    assert index.search_entity("Рэбекка Блэе")["results"] == []


def test_fts_query_is_escaped_from_user_syntax(index):
    index.import_nodes([node("n1", "docs/A.md", "обычный текст для поиска")])
    response = index.search('обычный OR NEAR(*) " ; DROP TABLE nodes;--')
    assert isinstance(response["results"], list)
    assert index.get_node("n1") is not None


def test_metadata_update_keeps_single_version(index):
    initial = node("n1", "docs/A.md", "same text", line=1)
    index.import_nodes([initial])
    relocated = dict(initial, line_start=20, line_end=20, heading_path=["Новый заголовок"])
    result = index.import_nodes([relocated])
    assert result["versions_created"] == 0
    current = index.get_node("n1")
    assert current["line_start"] == 20
    assert current["heading_path"] == ["Новый заголовок"]


def test_cli_check_entry_point_is_importable():
    from sfra_search.cli import build_parser
    parser = build_parser()
    args = parser.parse_args(["--db", ":memory:", "init"])
    assert args.command == "init"


def test_grouped_number_does_not_match_separate_numbers(index):
    index.import_nodes([
        node("n1", "docs/a.md", "В документе указаны отдельные числа 18 и 518, но нет общего значения."),
        node("n2", "docs/b.md", "Точное числовое значение составляет 18 518."),
    ])
    found = results(index, "18 518")
    ids = {item["node_id"] for item in found}
    assert ids == {"n2"}


def test_transaction_rolls_back_entire_batch_on_runtime_failure(index, monkeypatch):
    original = index._insert_fts
    calls = {"n": 0}

    def fail_on_second(conn, version_id, item):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated write failure")
        return original(conn, version_id, item)

    monkeypatch.setattr(index, "_insert_fts", fail_on_second)
    with pytest.raises(RuntimeError, match="simulated"):
        index.import_nodes([
            node("n1", "docs/a.md", "first node"),
            node("n2", "docs/b.md", "second node"),
        ])
    assert index.check()["active_nodes"] == 0
    assert not results(index, "first")


def test_memory_database_uses_shared_connection_lifetime():
    memory = SFRAIndex(":memory:")
    memory.import_nodes([node("n1", "docs/a.md", "memory index")])
    assert results(memory, "memory")


def test_decimal_numbers_are_exact(index):
    index.import_nodes([
        node("n1", "docs/a.md", "Точность 18 518,25."),
        node("n2", "docs/b.md", "Точность 18518,26."),
    ])
    found = results(index, "18 518,25")
    assert {item["node_id"] for item in found} == {"n1"}


def test_import_proposes_entity_candidates_without_confirming_them(index):
    index.import_nodes([node(
        "n1", "персонажи/Дафна Гринграсс.md",
        "Дафна Гринграсс пришла. Дафна Гринграсс улыбнулась.",
        heading=["Персонажи", "Дафна Гринграсс"],
    )])
    candidates = index.list_entity_candidates()
    assert any(c["candidate_text"] == "Дафна Гринграсс" for c in candidates)
    # Candidate harvesting is navigation-only; it must not create an entity or mention.
    assert index.search_entity("Дафна Гринграсс")["results"] == []


def test_confirmed_alias_matches_hyphenated_and_spaced_name(index):
    index.import_nodes([
        node("n1", "персонажи/Генрих.md", "Генрих-Фауст прибыл. Генрих Фауст сел.")
    ])
    index.create_entity("heinrich", "Генрих Фауст")
    found = index.search_entity("Генрих Фауст")
    assert len(found["results"]) == 1
    assert len(index.mentions_for_entity("heinrich")) == 2


def test_normalizer_engine_is_recorded_in_database(index):
    check = index.check()
    assert check["morphology_engine"] == index.morphology.engine


def test_apostrophes_and_em_dash_variants(index):
    index.import_nodes([node("n1", "docs/names.md", "O'Connor встретил Генриха — Фауста.")])
    assert results(index, "O’Connor")
    assert results(index, "Генрих-Фауста") or results(index, "Генрих Фауста")


def test_entity_rank_precedes_title_and_body_matches(index):
    index.import_nodes([
        node("n1", "персонажи/Дафна Гринграсс.md", "Запись персонажа."),
        node("n2", "сюжет/Встреча.md", "Дафна Гринграсс входит в зал."),
    ])
    index.create_entity("daphne", "Дафна Гринграсс", primary_source_path="персонажи/Дафна Гринграсс.md")
    found = index.search("входит в зал", entities=["Дафна Гринграсс"])
    assert found["results"]
    # Entity matches use tier 1, ahead of lexical results.
    assert all(r["relevance"]["tier"] == 1 for r in found["results"])


def test_source_path_rejects_non_posix_or_traversal(index):
    bad = node("n1", "docs\\a.md", "x")
    with pytest.raises(ImportValidationError):
        index.import_nodes([bad])
    bad2 = node("n2", "../outside.md", "x")
    with pytest.raises(ImportValidationError):
        index.import_nodes([bad2])


@pytest.mark.parametrize(
    "bad_path",
    [
        "C:/outside.md",
        "C:relative.md",
        "c:relative.md",
        ".",
        " leading.md",
        "trailing.md ",
        "folder/" + chr(1) + "note.md",
        "folder/" + chr(127) + "note.md",
        "folder/" + chr(0x85) + "note.md",
        "folder/" + chr(0x9F) + "note.md",
    ],
)
def test_source_path_rejects_drive_prefix_edge_whitespace_and_control_characters(index, bad_path):
    with pytest.raises(ImportValidationError):
        index.import_nodes([node("bad-path", bad_path, "x")])


@pytest.mark.parametrize(
    "valid_path",
    [
        "1:notes.md",
        "_:notes.md",
        "я:notes.md",
        "notes/1:chapter.md",
    ],
)
def test_source_path_accepts_posix_colons_without_drive_letter_prefix(index, valid_path):
    index.import_nodes([node("colon-path", valid_path, "x")])

    assert index.get_node("colon-path")["source_path"] == valid_path


def test_source_path_rejects_str_subclasses_before_calling_overrides(index):
    class HostilePath(str):
        def strip(self):
            raise AssertionError("overridden strip must not be called")

    bad = node("bad-path-subclass", "safe/entry.md", "x")
    bad["source_path"] = HostilePath("safe/entry.md")
    with pytest.raises(ImportValidationError, match="built-in string"):
        index.import_nodes([bad])
    assert index.check()["active_nodes"] == 0


def test_source_path_enforces_exact_utf8_byte_limit(index):
    ascii_boundary = "a" * 4096
    multibyte_boundary = "я" * 2048  # two UTF-8 bytes per code point
    index.import_nodes([
        node("ascii-boundary", ascii_boundary, "x"),
        node("multibyte-boundary", multibyte_boundary, "x"),
    ])
    assert index.get_node("ascii-boundary")["source_path"] == ascii_boundary
    assert index.get_node("multibyte-boundary")["source_path"] == multibyte_boundary

    with pytest.raises(ImportValidationError, match="4096 UTF-8 bytes"):
        index.import_nodes([node("ascii-overflow", "a" * 4097, "x")])
    with pytest.raises(ImportValidationError, match="4096 UTF-8 bytes"):
        index.import_nodes([node("multibyte-overflow", "я" * 2049, "x")])
    assert index.get_node("ascii-overflow") is None
    assert index.get_node("multibyte-overflow") is None


def test_source_path_rejects_unpaired_surrogates_before_import(index):
    with pytest.raises(ImportValidationError, match="valid UTF-8"):
        index.import_nodes([node("invalid-utf8", "folder/\ud800.md", "x")])
    assert index.check()["active_nodes"] == 0


def test_mixed_text_and_number_query_requires_both_parts(index):
    index.import_nodes([
        node("n1", "docs/one.md", "Население составляет 18 518 магов."),
        node("n2", "docs/two.md", "Население составляет 20 000 магов."),
        node("n3", "docs/three.md", "Население составляет 18 и 518 отдельных объектов."),
    ])
    found = results(index, "Население 18 518")
    assert {item["node_id"] for item in found} == {"n1"}


def test_canonical_alias_stays_confirmed_when_repeated_in_candidates(index):
    index.create_entity("daphne", "Дафна Гринграсс", aliases=["Дафна Гринграсс", "Дафна"])
    statuses = {a["alias_text"]: a["status"] for a in index.list_entity_aliases("daphne")}
    assert statuses["Дафна Гринграсс"] == "confirmed"
    assert statuses["Дафна"] == "candidate"


def test_reject_unknown_alias_records_rejection(index):
    index.create_entity("person", "Персонаж")
    index.reject_alias("person", "неподтверждённое имя")
    aliases = index.list_entity_aliases("person")
    assert any(a["alias_text"] == "неподтверждённое имя" and a["status"] == "rejected" for a in aliases)


def test_exact_numbers_are_indexed_in_document_title_and_heading(index):
    index.import_nodes([
        node("n1", "документы/18 518.md", "В документе нет этого числа в тексте.", heading=["Справка"]),
        node("n2", "документы/другое.md", "Здесь только другое содержание.", heading=["Значение 18 518"]),
    ])
    found = results(index, "18 518")
    assert {item["node_id"] for item in found} == {"n1", "n2"}


def test_exact_and_morphological_channels_are_separated(index):
    index.import_nodes([
        node("n1", "docs/one.md", "Магами пользовались редко."),
        node("n2", "docs/two.md", "Маг явился позже."),
    ])
    found = results(index, "маг")
    by_id = {item["node_id"]: item for item in found}
    assert by_id["n2"]["relevance"]["tier"] == 4
    assert by_id["n1"]["relevance"]["tier"] == 5
    assert by_id["n1"]["match_type"] == "morphological"


def test_stale_candidates_are_replaced_on_node_update(index):
    old = node("n1", "персонажи/Один.md", "Александр Долохов и Александр Долохов.")
    index.import_nodes([old])
    assert any(c["candidate_text"] == "Александр Долохов" for c in index.list_entity_candidates())
    new = node("n1", "персонажи/Один.md", "В документе остался только нейтральный текст.")
    index.import_nodes([new])
    assert not any(c["candidate_text"] == "Александр Долохов" for c in index.list_entity_candidates())


def test_candidate_records_are_removed_when_node_is_deleted(index):
    index.import_nodes([node("n1", "персонажи/Один.md", "Александр Долохов появился дважды: Александр Долохов.")])
    assert index.list_entity_candidates()
    index.import_nodes([], {"mode": "delta", "deleted_node_ids": ["n1"]})
    assert index.list_entity_candidates() == []



def test_get_node_returns_executor3_full_source_contract(index):
    original = "Первоначальный текст\nсо второй строкой."
    item = node("n1", "персонажи/Генрих Фауст.md", original, line=11)
    index.import_nodes([item])

    retrieved = index.get_node("n1", item["content_hash"])
    assert retrieved is not None
    assert retrieved["raw_text"] == original
    assert "excerpt" not in retrieved
    assert retrieved["content_hash"] == item["content_hash"]
    assert retrieved["line_start"] == 11
    assert retrieved["line_end"] == 12
    assert isinstance(retrieved["index_generation"], int)
    assert retrieved["index_generation"] >= 1
    assert retrieved["document_hash"] is None


def test_optional_document_hash_is_preserved_and_not_fabricated(index):
    item = node("n1", "docs/A.md", "node content")
    document_hash = "sha256:" + hashlib.sha256(b"full original markdown file").hexdigest()
    item["document_hash"] = document_hash
    index.import_nodes([item])
    assert index.get_node("n1")["document_hash"] == document_hash

    changed = node("n1", "docs/A.md", "changed node content")
    index.import_nodes([changed])
    # A changed source without a new whole-document hash must not retain stale provenance.
    assert index.get_node("n1")["document_hash"] is None


def test_invalid_optional_document_hash_is_rejected(index):
    item = node("n1", "docs/A.md", "text")
    item["document_hash"] = "not-a-sha256"
    with pytest.raises(ImportValidationError, match="document_hash"):
        index.import_nodes([item])


def test_search_hits_match_executor3_search_schema_basics(index):
    index.import_nodes([node("n1", "docs/A.md", "Точное содержание для проверки.", heading=["Проверка"])])
    response = results(index, "содержание")
    assert response
    hit = response[0]
    required = {"node_id", "source_path", "heading_path", "line_start", "line_end", "content_hash",
                "excerpt", "match_type", "match_reasons", "relevance"}
    assert required.issubset(hit)
    assert 1 <= hit["relevance"]["tier"] <= 6
    assert isinstance(hit["relevance"]["bm25"], (int, float))


def test_v1_database_migrates_to_v2_document_provenance(tmp_path):
    db_path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE documents (
            source_path TEXT PRIMARY KEY,
            state TEXT NOT NULL CHECK(state IN ('active','deleted')) DEFAULT 'active',
            last_generation INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE node_versions (
            version_id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            source_path TEXT NOT NULL,
            node_type TEXT NOT NULL,
            parent_node_id TEXT,
            heading_path_json TEXT NOT NULL,
            line_start INTEGER NOT NULL,
            line_end INTEGER NOT NULL,
            raw_text TEXT NOT NULL,
            title_original TEXT NOT NULL,
            path_original TEXT NOT NULL,
            heading_original TEXT NOT NULL,
            title_lemmas TEXT NOT NULL,
            heading_lemmas TEXT NOT NULL,
            raw_lemmas TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(node_id, content_hash)
        );
    """)
    conn.close()

    migrated = SFRAIndex(db_path)
    conn = sqlite3.connect(db_path)
    try:
        document_columns = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
        version_columns = {row[1] for row in conn.execute("PRAGMA table_info(node_versions)")}
        assert "document_hash" in document_columns
        assert {"index_generation", "document_hash"}.issubset(version_columns)
    finally:
        conn.close()
    assert migrated.check()["ok"]


def test_entity_search_returns_explicit_primary_document_first(index):
    index.import_nodes([
        node("n1", "z/Other.md", "Дафна Гринграсс упоминается здесь."),
        node("n2", "a/Primary.md", "Карточка персонажа."),
    ])
    index.create_entity("daphne", "Дафна Гринграсс", primary_source_path="a/Primary.md")
    found = index.search_entity("Дафна Гринграсс")
    assert found["results"]
    assert found["results"][0]["node_id"] == "n2"
    assert found["results"][0]["is_primary_entity_document"] is True
    assert all(r["relevance"]["tier"] == 1 for r in found["results"])


def test_search_excerpt_is_bounded_but_get_node_returns_full_source(index):
    original = ("Начальный абзац без искомого термина. " * 30) + "Уникальный маркер контекста." + (" Хвостовой текст." * 30)
    item = node("n1", "docs/long.md", original)
    index.import_nodes([item])

    hit = results(index, "Уникальный маркер контекста")[0]
    full = index.get_node("n1", item["content_hash"])

    assert len(hit["excerpt"]) <= 422
    assert "Уникальный маркер" in hit["excerpt"]
    assert full["raw_text"] == original
    assert len(full["raw_text"]) > len(hit["excerpt"])
    assert full["content_hash"] == hit["content_hash"]


def test_search_hit_has_executor3_provenance_and_rank_fields(index):
    item = node("n1", "docs/provenance.md", "Проверяемая исходная информация.")
    index.import_nodes([item])
    hit = results(index, "исходная")[0]

    assert hit["node_id"] == item["node_id"]
    assert hit["source_path"] == item["source_path"]
    assert hit["content_hash"] == item["content_hash"]
    assert hit["line_start"] == 1 and hit["line_end"] == 1
    assert hit["heading_path"] == []
    assert isinstance(hit["match_reasons"], list)
    assert 1 <= hit["relevance"]["tier"] <= 6
    assert isinstance(hit["relevance"]["bm25"], (float, int))
    source = index.get_node(hit["node_id"], hit["content_hash"])
    assert source["raw_text"] == item["raw_text"]
    assert source["index_generation"] >= 1
    assert source["document_hash"] is None

def test_gq010_related_split_nodes_survive_but_unrelated_decoy_is_rejected(index):
    batch_cycles = node(
        "batch_cycles", "north/batches.md",
        "Партия Север завершила 18 518 циклов.",
    )
    batch_conditions = node(
        "batch_conditions", "north/batches.md",
        "Температура партии Север была зафиксирована отдельно.",
        line=2,
    )
    batch_conditions["parent_node_id"] = "batch_cycles"
    decoy_cycles = node(
        "decoy_cycles", "south/decoy-run.md",
        "Южная партия завершила 18 519 циклов.",
    )
    index.import_nodes([batch_cycles, batch_conditions, decoy_cycles])

    found = results(index, "партия Север число циклов и температура")
    found_ids = {item["node_id"] for item in found}
    assert {"batch_cycles", "batch_conditions"}.issubset(found_ids)
    assert "decoy_cycles" not in found_ids

    # The same decoy remains retrievable when the user explicitly asks for South.
    south = results(index, "Южная партия циклов")
    assert "decoy_cycles" in {item["node_id"] for item in south}


def test_gq036_single_morphology_hit_does_not_satisfy_multitoken_query(index):
    index.import_nodes([
        node("launch_z9", "dependencies/chain.md", "Инструкция для узла Z-9."),
    ])

    found = results(index, "узел с двумя несовместимыми версиями")
    assert found == []

    # A genuine one-token query still uses the ordinary exact/morphology channels.
    single_token = results(index, "узел")
    assert "launch_z9" in {item["node_id"] for item in single_token}


def test_partial_fallback_keeps_local_two_term_anchor_match(index):
    index.import_nodes([
        node("alpha", "docs/alpha.md", "Проект Альфа содержит краткое описание."),
        node("beta", "docs/beta.md", "Проект Бета содержит краткое описание."),
    ])

    found = results(index, "Проект Альфа дополнительное описание")
    found_ids = {item["node_id"] for item in found}
    assert "alpha" in found_ids
    assert "beta" not in found_ids
    alpha = next(item for item in found if item["node_id"] == "alpha")
    assert alpha["relevance"]["tier"] == 6
    assert "fts_exact_tokens_or_fallback" in alpha["match_reasons"] or "fts_morphology_or_fallback" in alpha["match_reasons"]


def test_partial_fallback_does_not_combine_terms_from_unrelated_documents(index):
    index.import_nodes([
        node("north", "docs/north.md", "Север отмечен на схеме."),
        node("temperature", "docs/temperature.md", "Температура отмечена на схеме."),
    ])

    assert results(index, "Север температура") == []


def test_exact_number_control_remains_independent_of_partial_fallback(index):
    index.import_nodes([
        node("target_18518", "numbers/target.md", "Измерено 18 518 циклов."),
        node("decoy_18519", "numbers/decoy.md", "Измерено 18 519 циклов."),
    ])

    assert {item["node_id"] for item in results(index, "18518")} == {"target_18518"}

def test_partial_fallback_preserves_single_rare_exact_hit_when_other_terms_are_absent(index):
    items = [
        node("bench_partial_target", "synthetic/partial/target.md",
             "Маяк был виден издалека, даже во время сильного снегопада.")
    ]
    items.extend(
        node(f"noise_{i}", f"synthetic/noise/{i}.md", f"Нейтральная запись номер {i}.")
        for i in range(5)
    )
    index.import_nodes(items)

    found = results(index, "заснеженный маяк")
    assert {item["node_id"] for item in found} == {"bench_partial_target"}
    assert found[0]["relevance"]["tier"] == 6
    assert "fts_exact_tokens_or_fallback" in found[0]["match_reasons"]


def test_partial_fallback_does_not_allow_single_morphology_anchor(index):
    index.import_nodes([
        node("launch_z9", "dependencies/chain.md", "Инструкция для узла Z-9.")
    ])

    assert results(index, "узел с двумя несовместимыми версиями") == []

def test_partial_fallback_does_not_combine_distinct_sections_in_one_document(index):
    north = node(
        "north_section", "docs/shared.md", "Пост Север расположен у моря.",
    )
    north["parent_node_id"] = "section_north"
    temperature = node(
        "temperature_section", "docs/shared.md", "Температура воздуха остаётся низкой.",
        line=5,
    )
    temperature["parent_node_id"] = "section_conditions"
    noise = [
        node(f"noise_{i}", f"docs/noise_{i}.md", f"Нейтральная запись номер {i}.")
        for i in range(5)
    ]
    index.import_nodes([north, temperature, *noise])

    # "поста" is a morphology-channel hit in a different parent section;
    # "температура" is an exact hit, rare enough to trip the exact-only path
    # unless hits from both channels are considered together.
    assert results(index, "поста температура") == []



def test_partial_exact_compatibility_rejects_common_same_token_morphology(index):
    items = [
        node("surface_form", "synthetic/surface.md", "Проверка положения датчика."),
        node("lemma_one", "synthetic/lemma-one.md", "Датчик установлен на панели."),
        node("lemma_two", "synthetic/lemma-two.md", "Датчик заменён после осмотра."),
        node("noise_one", "synthetic/noise-one.md", "Нейтральная заметка номер один."),
        node("noise_two", "synthetic/noise-two.md", "Нейтральная заметка номер два."),
        node("noise_three", "synthetic/noise-three.md", "Нейтральная заметка номер три."),
    ]
    index.import_nodes(items)

    # "датчика" is an exact surface hit in one document, but its lemma is
    # present in half of the active documents. That is not a rare partial hit.
    assert results(index, "датчика калибровка") == []


def test_partial_exact_compatibility_keeps_combined_rare_same_token_hit(index):
    items = [
        node("rare_surface", "synthetic/rare-surface.md", "Положение датчика проверено."),
        node("noise_one", "synthetic/rare-noise-one.md", "Нейтральная заметка номер один."),
        node("noise_two", "synthetic/rare-noise-two.md", "Нейтральная заметка номер два."),
        node("noise_three", "synthetic/rare-noise-three.md", "Нейтральная заметка номер три."),
        node("noise_four", "synthetic/rare-noise-four.md", "Нейтральная заметка номер четыре."),
        node("noise_five", "synthetic/rare-noise-five.md", "Нейтральная заметка номер пять."),
    ]
    index.import_nodes(items)

    found = results(index, "датчика калибровка")
    assert {item["node_id"] for item in found} == {"rare_surface"}
    assert found[0]["relevance"]["tier"] == 6
    assert "fts_exact_tokens_or_fallback" in found[0]["match_reasons"]


def test_partial_anchor_rejects_exact_rare_but_morphology_common_token(index):
    surface = node(
        "surface", "synthetic/shared.md", "Показания датчика записаны.",
    )
    sibling = node(
        "calibration", "synthetic/shared.md", "Калибровка завершена.",
        line=2,
    )
    sibling["parent_node_id"] = "surface"
    items = [
        surface,
        sibling,
        node("lemma_one", "synthetic/lemma-one.md", "Датчик установлен."),
        node("lemma_two", "synthetic/lemma-two.md", "Датчик заменён."),
        node("calibration_one", "synthetic/calibration-one.md", "Калибровка прибора выполнена."),
        node("calibration_two", "synthetic/calibration-two.md", "Калибровка системы завершена."),
    ]
    index.import_nodes(items)

    # Exact "датчика" is rare, but its morphology lemma is common. The other
    # query term is also common, so neither can be the <=2% anchor.
    assert results(index, "датчика калибровка") == []


def test_partial_anchor_keeps_rare_same_document_parent_child_match(index):
    parent = node(
        "lighthouse", "synthetic/local.md", "Маяк установлен у северного берега.",
    )
    child = node(
        "temperature", "synthetic/local.md", "Температура воды измерена отдельно.",
        line=2,
    )
    child["parent_node_id"] = "lighthouse"
    noise = [
        node(f"local_noise_{i}", f"synthetic/local-noise-{i}.md", f"Нейтральная запись номер {i}.")
        for i in range(5)
    ]
    index.import_nodes([parent, child, *noise])

    found = results(index, "маяк температура")
    found_ids = {item["node_id"] for item in found}
    assert {"lighthouse", "temperature"}.issubset(found_ids)
    assert all(
        item["relevance"]["tier"] == 6
        for item in found
        if item["node_id"] in {"lighthouse", "temperature"}
    )


def test_partial_morphology_does_not_count_inflection_variants_as_distinct_terms(index):
    items = [
        node("single_lemma", "synthetic/one-lemma.md", "Датчик установлен на панели.")
    ]
    items.extend(
        node(f"lemma_noise_{i}", f"synthetic/lemma-noise-{i}.md", f"Нейтральная заметка номер {i}.")
        for i in range(50)
    )
    index.import_nodes(items)

    # Both original forms normalize to the same lemma. They must not become
    # two independent morphology terms that admit a one-lemma OR fallback.
    assert results(index, "датчика датчиком неизвестная") == []


def test_mixed_numeric_query_prefers_complete_focused_sibling_group(index):
    root = node(
        "reform_root",
        "synthetic/retrieval/Государственная реформа 1944.md",
        "В 1944 году была принята государственная реформа. Роль короны оставалась церемониальной. "
        "Дамблдор получил особые полномочия; двойная система управления распределяла ответственность.",
    )
    root["node_type"] = "document"
    crown = node(
        "reform_crown",
        root["source_path"],
        "Роль короны в переходный период оставалась церемониальной; её полномочия были ограничены.",
        line=2,
        heading=["Государственное устройство", "Роль короны"],
    )
    crown["parent_node_id"] = "reform_root"
    dumbledore = node(
        "reform_dumbledore",
        root["source_path"],
        "Дамблдор получил исполнительные полномочия в рамках двойной системы управления.",
        line=3,
        heading=["Исполнительная власть", "Полномочия Дамблдора"],
    )
    dumbledore["parent_node_id"] = "reform_root"
    decoy = node(
        "reform_decoy",
        root["source_path"],
        "Некоторые полномочия отдельных ведомств описаны отдельно.",
        line=4,
        heading=["Неполный контекст"],
    )
    decoy["parent_node_id"] = "reform_root"
    index.import_nodes([root, crown, dumbledore, decoy])

    found = results(index, "роль короны Дамблдор двойная система полномочия 1944")
    found_ids = [item["node_id"] for item in found]

    assert "reform_root" in found_ids
    assert "reform_decoy" not in found_ids
    assert found_ids.index("reform_crown") < found_ids.index("reform_root")
    assert found_ids.index("reform_dumbledore") < found_ids.index("reform_root")
    assert "focused_structural_group" in next(
        item for item in found if item["node_id"] == "reform_crown"
    )["match_reasons"]
    assert "broad_document_fallback" in next(
        item for item in found if item["node_id"] == "reform_root"
    )["match_reasons"]


def test_mixed_numeric_query_keeps_root_first_without_complete_sibling_coverage(index):
    root = node(
        "incomplete_root",
        "synthetic/retrieval/Incomplete 1944.md",
        "В 1944 году была принята реформа. Роль короны оставалась церемониальной. "
        "Дамблдор получил особые полномочия; двойная система управления распределяла ответственность.",
    )
    root["node_type"] = "document"
    crown = node(
        "incomplete_crown",
        root["source_path"],
        "Роль короны в переходный период оставалась церемониальной.",
        line=2,
        heading=["Государственное устройство", "Роль короны"],
    )
    crown["parent_node_id"] = "incomplete_root"
    decoy = node(
        "incomplete_decoy",
        root["source_path"],
        "Некоторые полномочия описаны отдельно.",
        line=3,
        heading=["Частичное совпадение"],
    )
    decoy["parent_node_id"] = "incomplete_root"
    index.import_nodes([root, crown, decoy])

    found = results(index, "роль короны Дамблдор двойная система полномочия 1944")
    found_ids = [item["node_id"] for item in found]

    assert found_ids[0] == "incomplete_root"
    assert "incomplete_crown" in found_ids
    assert "incomplete_decoy" not in found_ids
    assert "broad_document_fallback" not in found[0]["match_reasons"]



def test_mixed_numeric_query_keeps_document_root_with_one_local_lexical_anchor(index):
    root = node(
        "single_anchor_root",
        "synthetic/retrieval/Магическая реформа 1944.md",
        "Реформа описана в отдельном документе.",
    )
    root["node_type"] = "document"
    index.import_nodes([root])

    found = results(index, "реформа полномочия 1944")

    assert [item["node_id"] for item in found] == ["single_anchor_root"]
    assert "exact_number:1944" in found[0]["match_reasons"]



def test_common_query_terms_allow_candidates_with_sufficient_local_evidence_in_parallel_same_basename_sources(index):
    items = [
        node(
            "sector_a_overview",
            "synthetic/archive/overview.md",
            "В секторе А хранится резервный датчик «Кедр».\n",
        ),
        node(
            "sector_b_overview",
            "synthetic/field/overview.md",
            "В секторе Б хранится основной датчик «Кедр».\n",
        ),
        node(
            "sensor_decoy",
            "synthetic/decoys/sensor.md",
            "Запасной датчик ожидает проверки.",
        ),
        node(
            "cedar_decoy",
            "synthetic/decoys/cedar.md",
            "Порода кедр используется для изготовления корпуса.",
        ),
    ]
    items.extend(
        node(
            f"neutral_{i}",
            f"synthetic/neutral/{i}.md",
            f"Нейтральная запись номер {i} без дополнительных наблюдений.",
        )
        for i in range(30)
    )
    index.import_nodes(items)

    found = results(index, "датчик Кедр из сектора А и сектора Б")
    by_id = {item["node_id"]: item for item in found}

    assert {"sector_a_overview", "sector_b_overview"} <= set(by_id)
    assert by_id["sector_a_overview"]["source_path"] == "synthetic/archive/overview.md"
    assert by_id["sector_b_overview"]["source_path"] == "synthetic/field/overview.md"
    assert (
        Path(by_id["sector_a_overview"]["source_path"]).name
        == Path(by_id["sector_b_overview"]["source_path"]).name
    )
    assert by_id["sector_a_overview"]["source_path"] != by_id["sector_b_overview"]["source_path"]
    assert "sensor_decoy" not in by_id
    assert "cedar_decoy" not in by_id


def test_full_document_and_hit_does_not_mask_linked_alias_and_specialty_sections(tmp_path):
    source_path = "synthetic/entities/aylin-profile.md"
    root = node(
        "aylin_profile_document_root",
        source_path,
        (
            "# Карточка оператора\\n"
            "Айлin Веро (Aylin Vero) отвечает за калибровку узла «Орбита».\\n"
            "В записях смены её иногда обозначают как «Лин В.».\\n"
            "Основная специализация: оптические датчики и контроль дрейфа.\\n"
        ),
    )
    root["node_type"] = "document"

    identity = node(
        "aylin_identity",
        source_path,
        (
            "Айлin Веро (Aylin Vero) отвечает за калибровку узла «Орбита».\\n"
            "В записях смены её иногда обозначают как «Лин В.».\\n"
        ),
        line=2,
        heading=["Карточка оператора"],
    )
    identity["parent_node_id"] = "aylin_profile_document_root"

    specialty = node(
        "aylin_specialty",
        source_path,
        "Основная специализация: оптические датчики и контроль дрейфа.\\n",
        line=4,
        heading=["Карточка оператора"],
    )
    specialty["parent_node_id"] = "aylin_identity"

    index = SFRAIndex(tmp_path / "search-with-document-root.sqlite3")
    try:
        index.import_nodes([root, identity, specialty])
        found = {
            item["node_id"]
            for item in results(index, "Лин В. оптические датчики")
        }
    finally:
        index.close()

    assert {"aylin_identity", "aylin_specialty"} <= found
    assert "aylin_profile_document_root" not in found


def test_document_root_remains_when_no_multi_node_structural_group_qualifies(index):
    root = node(
        "single_document_root",
        "synthetic/notes/single-document.md",
        "Реформа полномочия доступны в 1944 году.",
    )
    root["node_type"] = "document"
    index.import_nodes([root])

    found = {item["node_id"] for item in results(index, "реформа полномочия 1944")}

    assert found == {"single_document_root"}


def test_partial_fallback_groups_root_sections_with_the_same_explicit_heading_path(index):
    launch = node(
        "launch_z9",
        "synthetic/dependencies/chain.md",
        "Перед запуском узла Z-9 необходимо проверить клапан K-2.",
        heading=["Цепочка допуска"],
    )
    valve = node(
        "valve_k2",
        "synthetic/dependencies/chain.md",
        "Проверка клапана требует подтверждения датчика D-5.",
        line=3,
        heading=["Цепочка допуска"],
    )
    sensor = node(
        "sensor_d5",
        "synthetic/dependencies/chain.md",
        "Датчик D-5 должен быть опломбирован.",
        line=4,
        heading=["Цепочка допуска"],
    )
    unrelated = node(
        "unrelated_sensor",
        "synthetic/dependencies/chain.md",
        "Датчик D-5 проходит отдельную проверку.",
        line=8,
        heading=["Сервисные сведения"],
    )
    noise = [
        node(
            f"dependency_noise_{i}",
            f"synthetic/dependency-noise/{i}.md",
            f"Нейтральная заметка номер {i}.",
        )
        for i in range(20)
    ]
    index.import_nodes([launch, valve, sensor, unrelated, *noise])

    launch_hits = {item["node_id"] for item in results(index, "запуск")}
    sensor_hits = {item["node_id"] for item in results(index, "датчик")}
    two_term_hits = {item["node_id"] for item in results(index, "запуск датчик")}
    assert "launch_z9" in launch_hits, f"launch-only candidate ids: {sorted(launch_hits)}"
    assert "valve_k2" in sensor_hits, f"sensor-only candidate ids: {sorted(sensor_hits)}"
    assert "launch_z9" in two_term_hits, f"two-term candidate ids: {sorted(two_term_hits)}"

    found = {item["node_id"] for item in results(
        index, "запуск Z-9 при недоступном датчике D-5"
    )}

    assert {"launch_z9", "valve_k2", "sensor_d5"} <= found
    assert "unrelated_sensor" not in found


def test_partial_fallback_does_not_combine_root_nodes_with_different_heading_paths(index):
    north = node(
        "north_section",
        "synthetic/sections/shared.md",
        "Пост Север расположен у моря.",
        heading=["Север"],
    )
    temperature = node(
        "temperature_section",
        "synthetic/sections/shared.md",
        "Температура воздуха остаётся низкой.",
        line=4,
        heading=["Условия"],
    )
    noise = [
        node(
            f"section_noise_{i}",
            f"synthetic/section-noise/{i}.md",
            f"Нейтральная заметка номер {i}.",
        )
        for i in range(10)
    ]
    index.import_nodes([north, temperature, *noise])

    assert results(index, "поста температура") == []


def test_distributed_multi_number_query_returns_same_heading_root_sections_without_decoys(index):
    heading = ["Цепочка допуска"]
    launch = node(
        "launch_z9",
        "synthetic/dependencies/chain.md",
        "Перед запуском узла Z-9 необходимо проверить клапан K-2.",
        heading=heading,
    )
    valve = node(
        "valve_k2",
        "synthetic/dependencies/chain.md",
        "Проверка клапана требует подтверждения датчика D-5.",
        line=3,
        heading=heading,
    )
    sensor = node(
        "sensor_d5",
        "synthetic/dependencies/chain.md",
        "Датчик D-5 должен быть опломбирован.",
        line=4,
        heading=heading,
    )
    same_heading_lexical_decoy = node(
        "same_heading_lexical_decoy",
        "synthetic/dependencies/chain.md",
        "Датчик ожидает отдельной проверки.",
        line=5,
        heading=heading,
    )
    same_heading_numeric_decoy = node(
        "same_heading_numeric_decoy",
        "synthetic/dependencies/chain.md",
        "Показание 5 записано без контекста.",
        line=6,
        heading=heading,
    )
    different_heading_decoy = node(
        "different_heading_decoy",
        "synthetic/dependencies/chain.md",
        "Датчик D-5 проходит отдельную сервисную проверку.",
        line=8,
        heading=["Сервисные сведения"],
    )
    noise = [
        node(
            f"numeric_group_noise_{i}",
            f"synthetic/numeric-group-noise/{i}.md",
            f"Нейтральная заметка номер {i}.",
        )
        for i in range(20)
    ]
    index.import_nodes([
        launch,
        valve,
        sensor,
        same_heading_lexical_decoy,
        same_heading_numeric_decoy,
        different_heading_decoy,
        *noise,
    ])

    found = {item["node_id"] for item in results(
        index, "запуск Z-9 при недоступном датчике D-5"
    )}

    assert {"launch_z9", "valve_k2", "sensor_d5"} <= found
    assert "same_heading_lexical_decoy" not in found
    assert "same_heading_numeric_decoy" not in found
    assert "different_heading_decoy" not in found


def test_distributed_numeric_root_group_excludes_same_heading_lexical_and_number_only_decoys(index):
    heading = ["Цепочка допуска"]
    launch = node(
        "launch_z9",
        "synthetic/dependencies/chain.md",
        "Перед запуском узла Z-9 необходимо проверить клапан K-2.",
        heading=heading,
    )
    valve = node(
        "valve_k2",
        "synthetic/dependencies/chain.md",
        "Проверка клапана требует подтверждения датчика D-5.",
        line=3,
        heading=heading,
    )
    sensor = node(
        "sensor_d5",
        "synthetic/dependencies/chain.md",
        "Датчик D-5 должен быть опломбирован.",
        line=4,
        heading=heading,
    )
    lexical_only = node(
        "same_heading_lexical_only",
        "synthetic/dependencies/chain.md",
        "Датчик ожидает отдельной проверки.",
        line=5,
        heading=heading,
    )
    numeric_only = node(
        "same_heading_numeric_only",
        "synthetic/dependencies/chain.md",
        "Показание 5 записано без контекста.",
        line=6,
        heading=heading,
    )
    different_heading = node(
        "different_heading_sensor",
        "synthetic/dependencies/chain.md",
        "Датчик D-5 проходит отдельную сервисную проверку.",
        line=8,
        heading=["Сервисные сведения"],
    )
    noise = [
        node(
            f"distributed_numeric_noise_{i}",
            f"synthetic/distributed-numeric-noise/{i}.md",
            f"Нейтральная заметка номер {i}.",
        )
        for i in range(20)
    ]
    index.import_nodes([
        launch,
        valve,
        sensor,
        lexical_only,
        numeric_only,
        different_heading,
        *noise,
    ])

    found = {item["node_id"] for item in results(
        index, "запуск Z-9 при недоступном датчике D-5"
    )}

    assert {"launch_z9", "valve_k2", "sensor_d5"} <= found
    assert "same_heading_lexical_only" not in found
    assert "same_heading_numeric_only" not in found
    assert "different_heading_sensor" not in found


def test_partial_fallback_keeps_rare_exact_name_when_other_query_terms_are_common_morphology_hits(index):
    items = [
        node(
            "aylin_identity",
            "profiles/identity.md",
            "Aylin identity record.",
        )
    ]
    items.extend(
        node(
            f"generic_{i}",
            f"synthetic/generic/{i}.md",
            "Прочитали все документы профили участников.",
        )
        for i in range(49)
    )
    index.import_nodes(items)

    # The generic query words are present through morphology, not as the exact
    # surface forms used by the query. Aylin is the only exact lexical anchor.
    assert "aylin_identity" not in {
        item["node_id"] for item in results(index, "прочитать весь документ профиля")
    }
    assert len(index.search("прочитать", limit=100)["results"]) >= 49

    found = results(index, "прочитать весь документ профиля Aylin")
    assert {item["node_id"] for item in found} == {"aylin_identity"}
    assert found[0]["relevance"]["tier"] == 6
    assert "fts_exact_tokens_or_fallback" in found[0]["match_reasons"]


def test_partial_fallback_rejects_exact_name_above_rare_anchor_threshold(index):
    items = [
        node("aylin_one", "profiles/one.md", "Aylin Vero identity record one."),
        node("aylin_two", "profiles/two.md", "Aylin Vero identity record two."),
    ]
    items.extend(
        node(
            f"generic_{i}",
            f"synthetic/generic/{i}.md",
            "Прочитали все документы профили участников.",
        )
        for i in range(48)
    )
    index.import_nodes(items)

    # Two exact Aylin hits among 50 active documents exceed the 2% rare-anchor
    # ceiling; common generic morphology terms must not turn them into hits.
    found = results(index, "прочитать весь документ профиля Aylin")
    assert found == []

def test_partial_fallback_keeps_unique_full_name_anchor_in_32_document_index(index):
    items = [
        node(
            "aylin_identity",
            "profiles/identity.md",
            "Aylin Vero отвечает за калибровку узла Орбита.",
        )
    ]
    items.extend(
        node(
            f"generic_{i}",
            f"synthetic/generic/{i}.md",
            "Прочитали все документы профили участников.",
        )
        for i in range(31)
    )
    index.import_nodes(items)

    # The only exact token occurs in 1/32 documents (3.125%), above the
    # generic 2% anchor ceiling. It is admitted only because the query and
    # hash-indexed source agree on a unique full two-word proper name.
    name_query = "прочитать весь документ профиля Aylin"
    found = results(index, name_query)
    assert {item["node_id"] for item in found} == {"aylin_identity"}
    assert found[0]["relevance"]["tier"] == 6
    assert "fts_exact_tokens_or_fallback" in found[0]["match_reasons"]


def test_partial_fallback_does_not_promote_unique_title_case_word_without_full_name(index):
    items = [
        node("aylin_identity", "profiles/identity.md", "Aylin profile record.")
    ]
    items.extend(
        node(
            f"generic_{i}",
            f"synthetic/generic/{i}.md",
            "Прочитали все документы профили участников.",
        )
        for i in range(10)
    )
    index.import_nodes(items)

    # A unique capitalized token alone is not enough: this 1/11 word has
    # no matching two-word proper name in the source.
    found = results(index, "прочитать весь документ профиля Aylin")
    assert "aylin_identity" not in {item["node_id"] for item in found}

def test_partial_fallback_keeps_unique_name_when_other_exact_terms_hit_unrelated_documents(index):
    profile_path = "synthetic/entities/aylin-profile.md"
    document_text = (
        "# Карточка оператора\n"
        "Айлin Веро (Aylin Vero) отвечает за калибровку узла «Орбита».\n"
        "В записях смены её иногда обозначают как «Лин В.».\n"
        "Основная специализация: оптические датчики и контроль дрейфа.\n"
    )
    root = node("profile_root", profile_path, document_text)
    root["node_type"] = "document"
    root["heading_path"] = ["Карточка оператора"]
    identity_text = (
        "Айлin Веро (Aylin Vero) отвечает за калибровку узла «Орбита».\n"
        "В записях смены её иногда обозначают как «Лин В.».\n"
    )
    identity = node("aylin_identity", profile_path, identity_text, line=2)
    identity["node_type"] = "section"
    identity["heading_path"] = ["Карточка оператора"]
    specialty = node(
        "aylin_specialty",
        profile_path,
        "Основная специализация: оптические датчики и контроль дрейфа.\n",
        line=4,
    )
    specialty["node_type"] = "section"
    specialty["heading_path"] = ["Карточка оператора"]

    items = [
        root,
        identity,
        specialty,
        node("exact_read", "queries/read.md", "прочитать"),
        node("exact_whole", "queries/whole.md", "весь"),
        node("exact_document", "queries/document.md", "документ"),
        node("exact_profile", "queries/profile.md", "профиля"),
    ]
    items.extend(
        node(
            f"filler_{i}",
            f"synthetic/filler/{i}.md",
            "Независимая запись без ключевых слов запроса.",
        )
        for i in range(25)
    )
    index.import_nodes(items)

    # This mirrors gq-030: the unique full-name source represents 1/30
    # active documents, while each generic exact query word has a hit in a
    # different document. None of those unrelated hits may suppress Aylin.
    found = results(index, "прочитать весь документ профиля Aylin")
    assert {item["node_id"] for item in found} == {"aylin_identity"}

def test_unique_name_anchor_suppresses_unrelated_exact_group_candidates(index):
    profile_path = "profiles/aylin-profile.md"
    root_text = (
        "# Карточка оператора\\n"
        "Айлin Веро (Aylin Vero) отвечает за калибровку узла Орбита.\\n"
        "В записях смены её иногда обозначают как Лин В.\\n"
        "Основная специализация: оптические датчики и контроль дрейфа.\\n"
    )
    root = node("profile_root", profile_path, root_text)
    root["node_type"] = "document"
    identity = node(
        "aylin_identity",
        profile_path,
        "Айлin Веро (Aylin Vero) отвечает за калибровку узла Орбита.\\n"
        "В записях смены её иногда обозначают как Лин В.",
        line=2,
    )
    specialty = node(
        "aylin_specialty",
        profile_path,
        "Основная специализация: оптические датчики и контроль дрейфа.",
        line=4,
    )
    items = [
        root,
        identity,
        specialty,
        node(
            "unrelated_exact_group",
            "journal/unrelated.md",
            "Прочитать документ о другой теме.",
        ),
    ]
    items.extend(
        node(
            f"generic_{i}",
            f"synthetic/generic/{i}.md",
            "Прочитали все документы профили участников.",
        )
        for i in range(30)
    )
    index.import_nodes(items)

    # Root and identity share one source document and both contain the proper
    # name. An unrelated source also satisfies generic exact-token grouping.
    # Only the narrowest typed source span should survive as the identity hit.
    found = results(index, "прочитать весь документ профиля Aylin")
    assert {item["node_id"] for item in found} == {"aylin_identity"}

def test_related_structural_version_ids_builds_only_explicit_same_document_groups():
    from sfra_search.db import _related_structural_version_ids

    rows = [
        {
            "version_id": 1,
            "source_path": "same.md",
            "node_id": "parent",
            "parent_node_id": None,
            "heading_path_json": "[]",
        },
        {
            "version_id": 2,
            "source_path": "same.md",
            "node_id": "identity",
            "parent_node_id": "parent",
            "heading_path_json": '["Profile"]',
        },
        {
            "version_id": 3,
            "source_path": "same.md",
            "node_id": "specialty",
            "parent_node_id": "parent",
            "heading_path_json": '["Profile"]',
        },
        {
            "version_id": 4,
            "source_path": "other.md",
            "node_id": "unrelated",
            "parent_node_id": "parent",
            "heading_path_json": '["Profile"]',
        },
        {
            "version_id": 5,
            "source_path": "same.md",
            "node_id": "lonely",
            "parent_node_id": None,
            "heading_path_json": "[]",
        },
    ]

    assert _related_structural_version_ids(rows) == {1, 2, 3}


def test_related_structural_version_ids_uses_linear_row_reads_for_large_sibling_groups():
    from sfra_search.db import _related_structural_version_ids

    class CountingRow:
        reads = 0

        def __init__(self, version_id: int) -> None:
            self.data = {
                "version_id": version_id,
                "source_path": "same.md",
                "node_id": f"node-{version_id}",
                "parent_node_id": "shared-parent",
                "heading_path_json": "[]",
            }

        def __getitem__(self, key):
            type(self).reads += 1
            return self.data[key]

    rows = [CountingRow(index) for index in range(5_000)]
    CountingRow.reads = 0

    selected = _related_structural_version_ids(rows)

    assert selected == set(range(5_000))
    assert CountingRow.reads == len(rows) * 5



def test_related_structural_groups_do_not_merge_duplicate_heading_paths_across_parents():
    from sfra_search.db import _related_structural_version_ids

    # Identical heading text can appear in separate branches of the same
    # document. Textual path equality alone is not a structural relationship.
    rows = [
        {
            "version_id": 11,
            "source_path": "same.md",
            "node_id": "first-duplicate-heading",
            "parent_node_id": "first-parent",
            "heading_path_json": '["Profile"]',
        },
        {
            "version_id": 12,
            "source_path": "same.md",
            "node_id": "second-duplicate-heading",
            "parent_node_id": "second-parent",
            "heading_path_json": '["Profile"]',
        },
    ]

    assert _related_structural_version_ids(rows) == set()


def test_partial_fallback_does_not_combine_duplicate_heading_paths_across_parent_branches(index):
    source_path = "synthetic/sections/duplicate-heading-branches.md"
    first_parent = node(
        "first_branch_parent",
        source_path,
        "Сведения первой структурной ветви.",
        heading=["Профиль"],
    )
    second_parent = node(
        "second_branch_parent",
        source_path,
        "Сведения второй структурной ветви.",
        line=5,
        heading=["Профиль"],
    )
    first = node(
        "first_branch_section",
        source_path,
        "Пост Север расположен у моря.",
        line=2,
        heading=["Профиль"],
    )
    first["parent_node_id"] = "first_branch_parent"
    second = node(
        "second_branch_section",
        source_path,
        "Температура воздуха остаётся низкой.",
        line=6,
        heading=["Профиль"],
    )
    second["parent_node_id"] = "second_branch_parent"
    noise = [
        node(
            f"duplicate_heading_noise_{i}",
            f"synthetic/duplicate-heading-noise/{i}.md",
            f"Нейтральная заметка номер {i}.",
        )
        for i in range(10)
    ]
    index.import_nodes([
        first_parent,
        first,
        second_parent,
        second,
        *noise,
    ])

    first_hits = {item["node_id"] for item in results(index, "поста")}
    second_hits = {item["node_id"] for item in results(index, "температура")}
    assert "first_branch_section" in first_hits
    assert "second_branch_section" in second_hits

    # Both terms are individually retrievable, but equal heading text under
    # different parent branches is not evidence that the sections are related.
    assert results(index, "поста температура") == []



def test_project_task_status_intent_retrieves_open_question_cues_without_assigning_status(index):
    source_path = "synthetic/open-questions/project.md"
    targets = [
        node(
            "open_policy",
            source_path,
            "Нужно ответить, каким образом магическая аристократия может перехватывать сферы влияния.",
            line=1,
            heading=["Открытый вопрос", "Политика"],
        ),
        node(
            "open_student_trial",
            source_path,
            "Остаётся определить, сохраняются ли после пробуждения приобретённые привычки и практические навыки. Также не решено, какой объём учебных знаний остаётся доступен.",
            line=3,
            heading=["Испытание", "Состояние учеников"],
        ),
        node(
            "open_space_tattoos",
            source_path,
            "Нужно продумать, насколько пространственные татуировки доступны и какие ограничения по количеству и нагрузке действуют.",
            line=5,
            heading=["Пространственная магия", "Доступность"],
        ),
        node(
            "open_ritual_inventory",
            source_path,
            "Нужно составить перечень магических и ритуальных объектов Великобритании после реформы.",
            line=7,
            heading=["История", "Объекты Великобритании"],
        ),
        node(
            "open_magic_limits",
            source_path,
            "Для нескольких дисциплин предстоит определить возможности и ограничения. Безопасное воздействие на чужую цель и механика извлечения воды пока не определены.",
            line=9,
            heading=["Система магии", "Открытые ограничения"],
        ),
    ]
    decoys = [
        node(
            "completed_task_decoy",
            "synthetic/open-questions/completed.md",
            "Задача выполнена, результат утверждён, текущий статус: завершено.",
            heading=["Завершённые дела"],
        ),
        node(
            "generic_need_decoy",
            "synthetic/open-questions/generic.md",
            "Нужно посетить занятие, соблюдать правила и обновить список литературы.",
            heading=["Обычные инструкции"],
        ),
        node(
            "negated_need_decoy",
            "synthetic/open-questions/negated.md",
            "Не нужно продумывать отдельный механизм: решение уже принято.",
            heading=["Утверждённое решение"],
        ),
    ]
    index.import_nodes([*targets, *decoys])

    found = results(
        index,
        "Какие актуальные задачи проекта указаны в заметках ГП и каков их текущий статус?",
    )
    found_by_id = {item["node_id"]: item for item in found}
    expected = {item["node_id"] for item in targets}
    forbidden = {item["node_id"] for item in decoys}

    assert expected <= set(found_by_id)
    assert forbidden.isdisjoint(found_by_id)
    for node_id in expected:
        assert "project_task_open_question_cue" in found_by_id[node_id]["match_reasons"]
        assert "status" not in found_by_id[node_id]
        assert "task_status" not in found_by_id[node_id]


def test_project_task_open_question_channel_requires_both_task_and_status_intent(index):
    index.import_nodes([
        node(
            "open_question_without_task_status_intent",
            "synthetic/open-questions/no-intent.md",
            "Нужно определить способ безопасного перемещения через портал.",
        )
    ])

    assert results(index, "текущий статус") == []
    assert results(index, "как распределены проектные задачи") == []



def test_open_question_candidate_discovery_is_bounded_before_result_projection(index):
    index.import_nodes([
        node(
            f"open_question_{number:02d}",
            f"synthetic/open-question-candidates/{number:02d}.md",
            f"Нужно определить отдельный параметр ритуала номер {number}.",
            heading=["Открытый вопрос"],
        )
        for number in range(12)
    ])

    query = "Какие задачи проекта имеют текущий статус?"
    first = index.search(query, limit=200)["results"]
    second = index.search(query, limit=200)["results"]

    # Twelve active documents produce a nine-row cue-candidate allowance:
    # max(8, floor(12 / 12) + 8). The Python candidate set must not expand it.
    assert len(first) == 9
    assert [item["node_id"] for item in first] == [
        item["node_id"] for item in second
    ]



def test_empty_structural_root_is_retrieved_from_bounded_russian_metadata_aliases(index):
    empty_root = node(
        "empty_root",
        "synthetic/empty/blank-note.md",
        "",
    )
    empty_root["node_type"] = "section"
    index.import_nodes([empty_root])

    found = results(index, "проверить пустую корневую заметку")
    by_id = {item["node_id"]: item for item in found}

    assert "empty_root" in by_id
    assert by_id["empty_root"]["source_path"] == "synthetic/empty/blank-note.md"
    assert "empty_node_metadata_alias" in by_id["empty_root"]["match_reasons"]

    connection = index._connect()
    try:
        stored = connection.execute(
            "SELECT raw_text FROM node_versions WHERE node_id = ? "
            "ORDER BY version_id DESC LIMIT 1",
            ("empty_root",),
        ).fetchone()
    finally:
        connection.close()
    assert stored is not None
    assert stored["raw_text"] == ""


def test_empty_node_metadata_alias_does_not_promote_non_empty_or_unrelated_nodes(index):
    non_empty = node(
        "empty_root_with_content",
        "synthetic/empty/blank-note-content.md",
        "Техническое описание общего назначения без совпадающих слов.",
    )
    unrelated = node(
        "unrelated_empty_section",
        "synthetic/empty/other.md",
        "",
    )
    unrelated["node_type"] = "section"
    index.import_nodes([non_empty, unrelated])

    found = {item["node_id"] for item in results(index, "проверить пустую корневую заметку")}

    assert "empty_root_with_content" not in found
    assert "unrelated_empty_section" not in found


def test_empty_node_metadata_alias_candidates_are_bounded_and_deterministic(index):
    index.import_nodes([
        node(
            f"empty_candidate_{number:02d}",
            f"synthetic/empty/blank/root-note/{number:02d}.md",
            "",
            heading=["Открытый раздел"],
        )
        for number in range(12)
    ])

    query = "проверить пустую корневую заметку"
    first = index.search(query, limit=200)["results"]
    second = index.search(query, limit=200)["results"]

    # Twelve active documents receive a nine-row metadata candidate allowance.
    assert len(first) == 9
    assert [item["node_id"] for item in first] == [
        item["node_id"] for item in second
    ]


@pytest.mark.parametrize("separator", [" ", "  ", "\t", "\n", "\u00a0"])
def test_project_task_status_intent_rejects_negated_requirement_cues_across_whitespace(index, separator):
    index.import_nodes([
        node(
            "negated_need_whitespace",
            "synthetic/open-questions/negated-need.md",
            f"Не{separator}нужно продумать отдельный механизм: решение уже принято.",
        ),
        node(
            "negated_requirement_whitespace",
            "synthetic/open-questions/negated-requirement.md",
            f"Не{separator}требует отдельного решения: вопрос закрыт.",
        ),
        node(
            "negated_future_whitespace",
            "synthetic/open-questions/negated-future.md",
            f"Не{separator}предстоит отдельно определить эту возможность.",
        ),
    ])

    assert results(index, "Какие задачи проекта имеют текущий статус?") == []


def test_project_task_status_intent_keeps_later_positive_cue_after_negated_phrase(index):
    index.import_nodes([
        node(
            "negative_then_positive_open_question",
            "synthetic/open-questions/negative-then-positive.md",
            "Не\nнужно продумывать общий механизм. Нужно определить отдельный параметр.",
        )
    ])

    found = results(index, "Какие задачи проекта имеют текущий статус?")
    assert [item["node_id"] for item in found] == ["negative_then_positive_open_question"]


def test_project_task_status_intent_keeps_explicit_unresolved_state_cues(index):
    index.import_nodes([
        node(
            "explicit_unresolved_state",
            "synthetic/open-questions/unresolved-state.md",
            "Пока не решено, каким образом безопасно перемещать объект через портал.",
            heading=["Открытый вопрос", "Перемещение"],
        )
    ])

    found = results(index, "Какие задачи проекта имеют текущий статус?")
    assert [item["node_id"] for item in found] == ["explicit_unresolved_state"]


def test_task_status_intent_preserves_open_tasks_and_excludes_completed_decoys(index):
    index.import_nodes([
        node(
            "open_question_with_completed_history",
            "synthetic/open-questions/mixed-history.md",
            "Задача по подготовке пилота выполнена. При этом остаётся определить, "
            "какие навыки сохраняются после завершения испытания.",
            heading=["Испытание", "Открытый вопрос"],
        ),
        node(
            "closed_task_matching_status_terms",
            "synthetic/open-questions/closed-match.md",
            "Задача завершена, результат утверждён, текущий статус: выполнено.",
            heading=["Завершённые задачи"],
        ),
        node(
            "closed_task_with_descriptor",
            "synthetic/open-questions/closed-descriptor.md",
            "Задача по подготовке пилота полностью выполнена.",
            heading=["Завершённые задачи"],
        ),
        node(
            "not_finished_task",
            "synthetic/open-questions/not-finished.md",
            "Задача не выполнена, текущий статус: в работе.",
            heading=["Текущая работа"],
        ),
    ])

    found = results(
        index,
        "Какие актуальные задачи проекта указаны в заметках ГП и каков их текущий статус?",
    )
    found_ids = {item["node_id"] for item in found}

    assert "open_question_with_completed_history" in found_ids
    assert "closed_task_matching_status_terms" not in found_ids
    assert "closed_task_with_descriptor" not in found_ids
    assert "not_finished_task" in found_ids
    unfinished = next(item for item in found if item["node_id"] == "not_finished_task")
    assert "explicit_open_task_status_cue" in unfinished["match_reasons"]
    assert unfinished["relevance"]["tier"] == 6





def test_search_rejects_oversized_query_before_opening_database(index, monkeypatch) -> None:
    def unexpected_connect():
        raise AssertionError("query validation must happen before opening SQLite")

    monkeypatch.setattr(index, "_connect", unexpected_connect)
    with pytest.raises(ValueError, match="character search limit"):
        index.search("x" * (MAX_SEARCH_QUERY_CHARS + 1))


def test_search_bounds_entity_iterable_consumption_before_database_access(index, monkeypatch) -> None:
    consumed: list[int] = []

    def too_many_entities():
        for number in range(MAX_SEARCH_ENTITY_NAMES + 100):
            consumed.append(number)
            yield f"Entity {number}"

    def unexpected_connect():
        raise AssertionError("entity validation must happen before opening SQLite")

    monkeypatch.setattr(index, "_connect", unexpected_connect)
    with pytest.raises(ValueError, match="name search limit"):
        index.search("query", entities=too_many_entities())

    assert len(consumed) == MAX_SEARCH_ENTITY_NAMES + 1


@pytest.mark.parametrize(
    "entities",
    [
        "one entity",
        b"one entity",
        bytearray(b"one entity"),
        [""],
        [" "],
        ["x" * (MAX_SEARCH_ENTITY_CHARS + 1)],
        [object()],
    ],
)
def test_search_rejects_invalid_entity_filter_shapes_before_database_access(
    index,
    monkeypatch,
    entities,
) -> None:
    def unexpected_connect():
        raise AssertionError("entity validation must happen before opening SQLite")

    monkeypatch.setattr(index, "_connect", unexpected_connect)
    with pytest.raises((TypeError, ValueError)):
        index.search("query", entities=entities)



@pytest.mark.parametrize("limit", [True, 1.5, "20", None, object()])
def test_search_rejects_non_builtin_limit_before_opening_database(index, monkeypatch, limit) -> None:
    def unexpected_connect():
        raise AssertionError("limit validation must happen before opening SQLite")

    monkeypatch.setattr(index, "_connect", unexpected_connect)
    with pytest.raises(TypeError, match="built-in integer"):
        index.search("query", limit=limit)


def test_search_clamps_builtin_limit_to_supported_result_range() -> None:
    from sfra_search.normalize import validate_search_limit

    assert validate_search_limit(-10) == 1
    assert validate_search_limit(1) == 1
    assert validate_search_limit(20) == 20
    assert validate_search_limit(MAX_SEARCH_RESULTS + 1) == MAX_SEARCH_RESULTS


def test_search_limit_rejects_int_subclasses_without_calling_custom_conversion() -> None:
    from sfra_search.normalize import validate_search_limit

    class HostileInt(int):
        def __int__(self):
            raise AssertionError("custom __int__ must never be invoked")

    with pytest.raises(TypeError, match="built-in integer"):
        validate_search_limit(HostileInt(20))


def test_search_rejects_str_subclass_query_before_opening_database(index, monkeypatch) -> None:
    class HostileString(str):
        def __len__(self):
            raise AssertionError("custom __len__ must never be invoked")

        def strip(self):
            raise AssertionError("custom strip must never be invoked")

    def unexpected_connect():
        raise AssertionError("query validation must happen before opening SQLite")

    monkeypatch.setattr(index, "_connect", unexpected_connect)
    with pytest.raises(TypeError, match="built-in string"):
        index.search(HostileString("query"))



@pytest.mark.parametrize("limit", [True, 1.5, "20", None])
def test_search_entity_rejects_non_builtin_limit_before_opening_database(index, monkeypatch, limit) -> None:
    def unexpected_connect():
        raise AssertionError("entity limit validation must happen before opening SQLite")

    monkeypatch.setattr(index, "_connect", unexpected_connect)
    with pytest.raises(TypeError, match="built-in integer"):
        index.search_entity("Генрих Фауст", limit=limit)



def test_search_rejects_too_many_unique_terms_before_opening_database(index, monkeypatch) -> None:
    query = " ".join(f"термин{number:03d}" for number in range(MAX_SEARCH_QUERY_TERMS + 1))

    def unexpected_connect():
        raise AssertionError("query term validation must happen before opening SQLite")

    monkeypatch.setattr(index, "_connect", unexpected_connect)
    with pytest.raises(ValueError, match="term search limit"):
        index.search(query)


def test_search_accepts_query_at_exact_unique_term_limit(index, monkeypatch) -> None:
    from sfra_search.normalize import validate_search_request

    query = " ".join(f"термин{number:03d}" for number in range(MAX_SEARCH_QUERY_TERMS))
    assert validate_search_request(query) == []


def test_search_normalizes_entity_iterator_setup_failure_before_database_access(
    index,
    monkeypatch,
) -> None:
    class BrokenIterable:
        def __iter__(self):
            raise RuntimeError("untrusted iterator setup detail")

    def unexpected_connect():
        raise AssertionError("entity iterator setup must fail before SQLite access")

    monkeypatch.setattr(index, "_connect", unexpected_connect)
    with pytest.raises(ValueError, match="entities could not be enumerated safely") as exc:
        index.search("query", entities=BrokenIterable())

    assert "untrusted iterator setup detail" not in str(exc.value)


def test_search_normalizes_entity_iterator_traversal_failure_before_database_access(
    index,
    monkeypatch,
) -> None:
    class BrokenIterator:
        def __init__(self) -> None:
            self.read_count = 0

        def __iter__(self):
            return self

        def __next__(self):
            self.read_count += 1
            if self.read_count == 1:
                return "Valid Entity"
            raise RuntimeError("untrusted iterator traversal detail")

    supplied = BrokenIterator()

    def unexpected_connect():
        raise AssertionError("entity iterator traversal must fail before SQLite access")

    monkeypatch.setattr(index, "_connect", unexpected_connect)
    with pytest.raises(ValueError, match="entity iterable could not be consumed safely") as exc:
        index.search("query", entities=supplied)

    assert supplied.read_count == 2
    assert "untrusted iterator traversal detail" not in str(exc.value)



def test_search_preflights_entity_name_length_before_blank_whitespace_check():
    from sfra_search.normalize import (
        MAX_SEARCH_ENTITY_CHARS,
        validate_search_request,
    )

    oversized_whitespace = " " * (MAX_SEARCH_ENTITY_CHARS + 1)
    with pytest.raises(
        ValueError,
        match="entity name exceeds the .*character search limit",
    ):
        validate_search_request("query", entities=[oversized_whitespace])
