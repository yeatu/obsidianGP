"""Synthetic diagnostics for broad-document versus focused-section retrieval."""
from __future__ import annotations

from sfra_search import SFRAIndex, calculate_content_hash


def make_node(
    node_id: str,
    *,
    node_type: str,
    text: str,
    parent: str | None = None,
    heading: list[str] | None = None,
    line: int = 1,
) -> dict:
    return {
        "node_id": node_id,
        "source_path": "synthetic/reform-1944.md",
        "node_type": node_type,
        "parent_node_id": parent,
        "heading_path": heading or [],
        "line_start": line,
        "line_end": line + text.count("\n"),
        "content_hash": calculate_content_hash(text),
        "raw_text": text,
    }


def test_characterize_broad_root_when_only_it_matches_all_query_terms(tmp_path):
    """Record the baseline when full-query evidence is spread across the root.

    The focused child contains the central concept but not the date.  The broad
    document root contains every query token across separate sentences.  This
    reproduces the real-corpus shape where a document-root AND match can prevent
    the partial structural fallback from discovering narrower children.
    """
    root_text = (
        "В 1944 году началась большая реформа государственного устройства. "
        "Распределение полномочий короны стало предметом обсуждения. "
        "Дамблдора назначили участником новой системы. "
        "Двойная система распределяла ответственность между учреждениями. "
        "Общий обзор содержит также сведения о других реформах."
    )
    focused_text = (
        "Двойная система распределяла полномочия между короной и Дамблдором. "
        "В этом разделе объясняется разграничение их функций."
    )
    decoy_text = (
        "Общие сведения о системе государственных учреждений и календаре реформ."
    )
    nodes = [
        make_node("document_root", node_type="document", text=root_text),
        make_node(
            "focused_section",
            node_type="section",
            text=focused_text,
            parent="document_root",
            heading=["Двойная система полномочий короны и Дамблдора"],
            line=2,
        ),
        make_node(
            "decoy_section",
            node_type="section",
            text=decoy_text,
            parent="document_root",
            heading=["Общие сведения"],
            line=3,
        ),
    ]
    index = SFRAIndex(tmp_path / "granularity.sqlite3")
    try:
        index.import_nodes(nodes)
        result = index.search("двойная система полномочий короны Дамблдора 1944")
        observed = [
            {
                "node_id": item["node_id"],
                "node_type": item["node_type"],
                "heading_path": item["heading_path"],
                "match_reasons": item["match_reasons"],
                "tier": item["relevance"]["tier"],
                "bm25": item["relevance"]["bm25"],
            }
            for item in result["results"]
        ]
        # Baseline characterization only. Issue #509 will replace this with
        # the desired focused-section acceptance once diagnosis is complete.
        assert [item["node_id"] for item in observed] == ["document_root"], observed
        assert observed[0]["tier"] == 4, observed
        assert "fts_exact_tokens" in observed[0]["match_reasons"], observed
        assert index.check()["ok"]
    finally:
        index.close()


def test_root_only_control_remains_retrievable(tmp_path):
    """A focused-section improvement must not remove legitimate root fallback."""
    root_text = (
        "В 1944 году двойная система полномочий короны и Дамблдора "
        "была описана только в общем документе."
    )
    index = SFRAIndex(tmp_path / "root-only.sqlite3")
    try:
        index.import_nodes([
            make_node("document_root", node_type="document", text=root_text),
        ])
        result = index.search("двойная система полномочий короны Дамблдора 1944")
        assert result["results"]
        assert result["results"][0]["node_id"] == "document_root"
    finally:
        index.close()
