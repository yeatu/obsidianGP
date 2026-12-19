from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from sfra_search import SFRAIndex


GOLD_CORPUS_RELATIVE_PATH = Path(
    "GPT/Нейросеть/Проекты/Аналитик 1/Сессия 4/Issue 41/corpus.v1.json"
)
GOLD_CORPUS_SHA256 = (
    "sha256:915304e812906f64003d9aacb0dd4b7701f7fbcf4f24fdc3cda21d1108b13068"
)


def _find_repository_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / GOLD_CORPUS_RELATIVE_PATH).is_file():
            return parent
    raise RuntimeError("Accepted synthetic gold corpus is not present in this checkout")


@pytest.fixture(scope="module")
def full_gold_e2_index(tmp_path_factory: pytest.TempPathFactory):
    corpus_bytes = (_find_repository_root() / GOLD_CORPUS_RELATIVE_PATH).read_bytes()
    actual_digest = "sha256:" + hashlib.sha256(corpus_bytes).hexdigest()
    assert actual_digest == GOLD_CORPUS_SHA256

    corpus = json.loads(corpus_bytes.decode("utf-8"))
    documents = corpus["documents"]
    managed_paths = [document["source_path"] for document in documents]
    assert len(managed_paths) == len(set(managed_paths))

    nodes: list[dict[str, object]] = []
    for document in documents:
        source_path = document["source_path"]
        for source_node in document["nodes"]:
            node = dict(source_node)
            node["source_path"] = source_path
            nodes.append(node)

    index_path = tmp_path_factory.mktemp("e2-full-gold-corpus") / "search.sqlite3"
    index = SFRAIndex(index_path)
    index.import_nodes(
        nodes,
        manifest={
            "schema": "sfra-node-batch/v1",
            "mode": "full_snapshot",
            "managed_source_paths": managed_paths,
            "deleted_node_ids": [],
        },
    )
    try:
        yield index
    finally:
        index.close()


def _search_ids(index: SFRAIndex, query: str) -> dict[str, dict[str, object]]:
    result = index.search(query, limit=100)
    return {item["node_id"]: item for item in result["results"]}


def test_full_gold_gq003_nested_list_target_is_retrieved_with_all_competing_terms_present(
    full_gold_e2_index: SFRAIndex,
):
    found = _search_ids(
        full_gold_e2_index,
        "правило остановки насоса при вибрации",
    )

    assert "nested_vibration_rule" in found
    assert found["nested_vibration_rule"]["source_path"] == "synthetic/notes/flat-brief.md"


def test_full_gold_gq017_parallel_same_basename_sources_are_both_retrieved_and_stay_distinct(
    full_gold_e2_index: SFRAIndex,
):
    found = _search_ids(
        full_gold_e2_index,
        "датчик Кедр из сектора А и сектора Б",
    )

    expected = {"sector_a_overview", "sector_b_overview"}
    assert expected <= set(found)
    assert found["sector_a_overview"]["source_path"] == "synthetic/archive/overview.md"
    assert found["sector_b_overview"]["source_path"] == "synthetic/field/overview.md"
    assert (
        Path(found["sector_a_overview"]["source_path"]).name
        == Path(found["sector_b_overview"]["source_path"]).name
    )
    assert (
        found["sector_a_overview"]["source_path"]
        != found["sector_b_overview"]["source_path"]
    )



def test_full_gold_gq030_document_scope_query_retrieves_profile_identity(
    full_gold_e2_index: SFRAIndex,
):
    found = _search_ids(
        full_gold_e2_index,
        "прочитать весь документ профиля Aylin",
    )

    assert "aylin_identity" in found
    assert (
        found["aylin_identity"]["source_path"]
        == "synthetic/entities/aylin-profile.md"
    )


def test_full_gold_gq007_russian_alias_retrieves_identity_and_specialty(
    full_gold_e2_index: SFRAIndex,
):
    found = _search_ids(
        full_gold_e2_index,
        "Лин В. оптические датчики",
    )

    expected = {"aylin_identity", "aylin_specialty"}
    assert expected <= set(found)
    assert found["aylin_identity"]["source_path"] == "synthetic/entities/aylin-profile.md"
    assert found["aylin_specialty"]["source_path"] == "synthetic/entities/aylin-profile.md"


def test_full_gold_gq007_prefers_alias_and_specialty_sections_over_document_root(
    full_gold_e2_index: SFRAIndex,
):
    corpus_bytes = (_find_repository_root() / GOLD_CORPUS_RELATIVE_PATH).read_bytes()
    corpus = json.loads(corpus_bytes.decode("utf-8"))
    document = next(
        item for item in corpus["documents"]
        if item["source_path"] == "synthetic/entities/aylin-profile.md"
    )
    document_root_id = "aylin-profile-document-root"
    document_root = {
        "node_id": document_root_id,
        "source_path": document["source_path"],
        "node_type": "document",
        "heading_path": [],
        "line_start": 1,
        "line_end": len(document["content"].splitlines()),
        "content_hash": "sha256:" + hashlib.sha256(
            document["content"].encode("utf-8")
        ).hexdigest(),
        "document_hash": document["document_hash"],
        "raw_text": document["content"],
        "parent_node_id": None,
    }
    full_gold_e2_index.import_nodes(
        [document_root],
        manifest={
            "schema": "sfra-node-batch/v1",
            "mode": "delta",
            "deleted_node_ids": [],
        },
    )

    found = _search_ids(
        full_gold_e2_index,
        "Лин В. оптические датчики",
    )

    expected = {"aylin_identity", "aylin_specialty"}
    assert expected <= set(found)
    assert document_root_id not in found


def test_full_gold_gq015_dependency_root_is_retrieved_before_b1_resolution(
    full_gold_e2_index: SFRAIndex,
):
    found = _search_ids(
        full_gold_e2_index,
        "запуск Z-9 при недоступном датчике D-5",
    )

    assert "launch_z9" in found
    assert found["launch_z9"]["source_path"] == "synthetic/dependencies/chain.md"


def test_full_gold_gq019_empty_root_is_retrieved_from_source_metadata(
    full_gold_e2_index: SFRAIndex,
):
    found = _search_ids(
        full_gold_e2_index,
        "проверить пустую корневую заметку",
    )

    assert "empty_root" in found
    assert found["empty_root"]["source_path"] == "synthetic/empty/blank-note.md"

    # E2 search deliberately returns metadata rather than source text. Verify
    # the empty body against the active indexed version without widening the
    # public search response contract.
    connection = full_gold_e2_index._connect()
    try:
        stored = connection.execute(
            "SELECT v.raw_text FROM nodes n "
            "JOIN node_versions v ON v.version_id = n.current_version_id "
            "WHERE n.node_id = ?",
            ("empty_root",),
        ).fetchone()
    finally:
        connection.close()
    assert stored is not None
    assert stored["raw_text"] == ""
