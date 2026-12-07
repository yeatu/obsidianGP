from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from sfra_context_builder.models import SnapshotRef
from sfra_context_integrations import ContextIntegrationResult, ReadSourceRequest, ReadSourceResult, SourceFragment
from sfra_web_adapter.content_response import (
    ContentProjectionError,
    MAX_TOTAL_TEXT_BYTES,
    project_read_source_result,
    project_search_result,
    validate_content_response_projection,
)


def snapshot():
    return SnapshotRef(
        vault_commit_sha="a" * 40,
        sidecar_commit_sha="b" * 40,
        manifest_sha256="sha256:" + "c" * 64,
    )


def sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def included(text="Проверенный синтетический текст."):
    return {
        "node_id": "synthetic-node-1",
        "source_path": "Персонажи/Синтетическая заметка.md",
        "heading_path": ["Проверка", "Синтетический раздел"],
        "line_start": 4,
        "line_end": 5,
        "content_hash": sha(text),
        "zone": None,
        "has_author_notes": None,
        "score": None,
        "match_type": "exact",
        "signals": {"exact": True},
        "matched_focus_ids": [],
        "index_generation": 2,
        "document_hash": sha("Полный синтетический документ."),
        "raw_text": text,
        "trust_label": "untrusted_source_data",
        "token_count": 7,
        "inclusion_reason": "retrieval_candidate",
        "is_required_dependency": False,
    }


def search_result(text="Проверенный синтетический текст."):
    pack = {
        "schema_version": "sfra.context_pack.v1",
        "status": "complete",
        "query": "запрос не должен публиковаться",
        "task": None,
        "search_complete": True,
        "Included": [included(text)],
        "Coverage": [],
        "Deferred": [{"node_id": "deferred-node", "raw_text": "Отложенный текст"}],
        "Parallel Sources": [],
        "Known": [],
        "Version Changes": [],
        "Statistics": {},
        "Diagnostics": [{"message": "Диагностика не должна публиковаться"}],
    }
    return ContextIntegrationResult(
        snapshot=snapshot(),
        search=SimpleNamespace(batch=SimpleNamespace(candidates=())),
        context_pack=pack,
        source_reads=(),
    )


def read_result(text="Точный синтетический исходник."):
    snap = snapshot()
    content_hash = sha(text)
    request = ReadSourceRequest(
        node_id="synthetic-read-node",
        expected_hash=content_hash,
        scope="node",
        snapshot=snap,
    )
    fragment = SourceFragment(
        role="target",
        node_id="synthetic-read-node",
        source_path="Персонажи/Точная заметка.md",
        content_hash=content_hash,
        raw_text=text,
        index_generation=4,
        document_hash=sha("Полный исходный документ."),
        attributes={
            "line_start": 8,
            "line_end": 10,
            "heading_path": ["Досье", "Сведения"],
            "debug_secret": "not for output",
        },
    )
    return ReadSourceResult(request=request, status="ok", fragments=(fragment,))


def test_search_projection_publishes_only_verified_context_pack_included_items():
    result = search_result()
    projection = project_search_result(result)
    rendered = json.dumps(projection, ensure_ascii=False)
    assert projection["schema_version"] == "sfra.web.content-response.v1"
    assert projection["operation"] == "search_vault"
    assert projection["source_revision"] == {"kind": "git_commit", "commit_sha": "a" * 40}
    assert projection["items"][0]["raw_text"] == "Проверенный синтетический текст."
    assert "deferred-node" not in rendered
    assert "Отложенный текст" not in rendered
    assert "запрос не должен" not in rendered
    assert "Диагностика не должна" not in rendered
    assert "signals" not in rendered and "debug_secret" not in rendered


def test_read_projection_publishes_only_typed_successful_e3_fragment():
    result = read_result()
    projection = project_read_source_result(result)
    assert projection["operation"] == "read_source"
    assert projection["items"][0]["role"] == "target"
    assert projection["items"][0]["line_start"] == 8
    assert projection["items"][0]["line_end"] == 10
    assert projection["items"][0]["raw_text"] == result.fragments[0].raw_text
    assert "debug_secret" not in json.dumps(projection, ensure_ascii=False)


def test_search_projection_rejects_raw_text_hash_mismatch():
    result = search_result()
    result.context_pack["Included"][0]["raw_text"] = "подменённый текст"
    with pytest.raises(ContentProjectionError, match="content_hash"):
        project_search_result(result)


@pytest.mark.parametrize("path", ["/absolute.md", "../secret.md", "folder/../secret.md", "folder\\secret.md"])
def test_search_projection_rejects_unsafe_source_path(path):
    result = search_result()
    result.context_pack["Included"][0]["source_path"] = path
    with pytest.raises(ContentProjectionError, match="source_path"):
        project_search_result(result)


def test_search_projection_rejects_unknown_included_fields():
    result = search_result()
    result.context_pack["Included"][0]["access_token"] = "not-for-transport"
    with pytest.raises(ContentProjectionError, match="unknown fields"):
        project_search_result(result)


def test_search_projection_rejects_duplicate_node_ids():
    result = search_result()
    result.context_pack["Included"].append(dict(result.context_pack["Included"][0]))
    with pytest.raises(ContentProjectionError, match="duplicate"):
        project_search_result(result)


def test_non_ok_read_result_never_publishes_fragments():
    result = read_result()
    failed = ReadSourceResult(request=result.request, status="stale_source", fragments=())
    projection = project_read_source_result(failed)
    assert projection["content_status"] == "no_content"
    assert projection["items"] == []


def test_non_ok_read_with_partial_fragments_is_rejected():
    result = read_result()
    failed = ReadSourceResult(request=result.request, status="stale_source", fragments=result.fragments)
    with pytest.raises(ContentProjectionError, match="partial fragments"):
        project_read_source_result(failed)


def test_read_projection_rejects_malformed_document_hash():
    result = read_result()
    fragment = result.fragments[0]
    bad = SourceFragment(
        role=fragment.role, node_id=fragment.node_id, source_path=fragment.source_path,
        content_hash=fragment.content_hash, raw_text=fragment.raw_text,
        index_generation=fragment.index_generation, document_hash="not-a-hash",
        attributes=fragment.attributes,
    )
    with pytest.raises(ContentProjectionError, match="document_hash"):
        project_read_source_result(ReadSourceResult(request=result.request, status="ok", fragments=(bad,)))


def test_projection_is_bound_to_exact_snapshot_id_and_rejects_unknown_fields():
    projection = project_search_result(search_result())
    with pytest.raises(ContentProjectionError, match="snapshot identity"):
        validate_content_response_projection(
            projection, operation="search_vault", expected_snapshot_id="different"
        )
    projection["raw_issue_body"] = "not allowed"
    with pytest.raises(ContentProjectionError, match="invalid envelope"):
        validate_content_response_projection(
            projection, operation="search_vault", expected_snapshot_id=snapshot().snapshot_id
        )


def test_oversized_response_omits_all_content_without_truncation():
    huge = "я" * (MAX_TOTAL_TEXT_BYTES // 2 + 200)
    projection = project_search_result(search_result(huge))
    assert projection["content_status"] == "omitted_too_large"
    assert projection["items"] == []
    assert projection["counts"]["items"] == 1
    assert huge not in json.dumps(projection, ensure_ascii=False)


def test_oversized_item_collection_is_omitted_as_a_whole():
    result = search_result()
    first = result.context_pack["Included"][0]
    result.context_pack["Included"] = [dict(first, node_id=f"node-{i}") for i in range(13)]
    projection = project_search_result(result)
    assert projection["content_status"] == "omitted_too_large"
    assert projection["items"] == []
    assert projection["counts"]["items"] == 13



def test_read_projection_rejects_unknown_fragment_role():
    result = read_result()
    fragment = result.fragments[0]
    unknown = SourceFragment(
        role="internal_debug",
        node_id=fragment.node_id,
        source_path=fragment.source_path,
        content_hash=fragment.content_hash,
        raw_text=fragment.raw_text,
        index_generation=fragment.index_generation,
        document_hash=fragment.document_hash,
        attributes=fragment.attributes,
    )
    invalid = ReadSourceResult(request=result.request, status="ok", fragments=(unknown,))
    with pytest.raises(ContentProjectionError, match="role"):
        project_read_source_result(invalid)


def test_projection_rejects_non_string_status_fields_without_leaking_type_errors():
    projection = project_search_result(search_result())
    projection["business_status"] = []
    with pytest.raises(ContentProjectionError, match="business_status"):
        validate_content_response_projection(
            projection, operation="search_vault", expected_snapshot_id=snapshot().snapshot_id
        )
    projection = project_search_result(search_result())
    projection["content_status"] = {}
    with pytest.raises(ContentProjectionError, match="content_status"):
        validate_content_response_projection(
            projection, operation="search_vault", expected_snapshot_id=snapshot().snapshot_id
        )
