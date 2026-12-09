from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from sfra_memory import cli
from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.capture import (
    build_b1_context_pack_request,
    build_computation_artifact_request,
    build_e1_index_snapshot_request,
    build_e2_index_snapshot_request,
    build_e2_retrieval_result_request,
)


def _source_binding():
    return {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "commit_sha": "a" * 40,
        "scope": "ГП/",
    }


def _build_synthetic_e1(tmp_path):
    state_dir = tmp_path / "e1-state"
    state = state_dir / "state"
    state.mkdir(parents=True)
    database = b"synthetic-e1-index-bytes-only"
    manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(database),
        "sqlite_schema_version": 2,
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "synthetic-fixture-only",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
        "workflow_run_id": "synthetic-e1-fixture",
        "updated_at": "2026-12-09T17:50:00Z",
    }
    (state / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (state / "structure.sqlite3").write_bytes(database)
    return build_e1_index_snapshot_request(
        request_id="batch-e1-snapshot",
        state_dir=state_dir,
        source_binding=_source_binding(),
        verify_state=lambda _root: manifest,
        created_at="2026-12-09T17:50:00Z",
    )


def _build_synthetic_e2_index(tmp_path):
    path = tmp_path / "e2-index.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO index_meta VALUES ('schema_version', '2');
        CREATE TABLE documents (source_path TEXT PRIMARY KEY);
        CREATE TABLE nodes (node_id TEXT PRIMARY KEY);
        CREATE TABLE node_versions (
            version_id INTEGER PRIMARY KEY,
            node_id TEXT NOT NULL,
            raw_text TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE node_fts USING fts5(raw_text);
        INSERT INTO documents VALUES ('__synthetic__/source.md');
        INSERT INTO nodes VALUES ('node-synthetic-e2');
        INSERT INTO node_versions VALUES (1, 'node-synthetic-e2', 'Synthetic source text only.');
        INSERT INTO node_fts(rowid, raw_text) VALUES (1, 'Synthetic source text only.');
    """)
    connection.commit()
    connection.close()
    payload = path.read_bytes()
    request = build_e2_index_snapshot_request(
        request_id="batch-e2-index",
        snapshot_bytes=payload,
        source_binding=_source_binding(),
        producer_version="0.1.0",
        created_at="2026-12-09T17:50:00Z",
    )
    return request, payload


def _build_synthetic_e2_retrieval():
    report = {
        "runtime": "one-shot-memory",
        "source_index": {
            "documents_active": 1,
            "documents_total": 1,
            "nodes_current": 1,
        },
        "search_index": {"inserted": 1},
        "entities_loaded": 0,
        "integrity": {"ok": True},
        "search": {
            "query": "synthetic query",
            "status": "ok",
            "results": [{
                "node_id": "node-synthetic-e2",
                "content_hash": "sha256:" + "c" * 64,
                "source_path": "__synthetic__/source.md",
                "excerpt": "Synthetic source excerpt only.",
            }],
        },
    }
    request = build_e2_retrieval_result_request(
        request_id="batch-e2-retrieval",
        search_report=report,
        source_binding=_source_binding(),
        producer_version="0.1.0",
        created_at="2026-12-09T17:50:00Z",
    )
    return request, canonical_json_bytes(report)


def _build_synthetic_b1():
    pack = {
        "schema_version": "sfra.context_pack.v1",
        "status": "complete",
        "query": "synthetic context query",
        "Included": [{
            "node_id": "node-synthetic-e2",
            "content_hash": "sha256:" + "c" * 64,
            "raw_text": "Synthetic source excerpt only.",
            "trust_label": "untrusted_source_data",
            "inclusion_reason": "retrieval_candidate",
        }],
        "Coverage": [],
        "Deferred": [],
        "Parallel Sources": [],
        "Known": [],
        "Version Changes": [],
        "Statistics": {
            "retrieved_count": 1,
            "included_count": 1,
            "deferred_count": 0,
            "known_count": 0,
            "not_found_aspect_count": 0,
            "focus_count": 0,
            "coverage_available_ratio": None,
            "coverage_included_ratio": None,
            "budget_tokens": 100,
            "tokens_used": 5,
            "response_tokens_estimated": 0,
            "token_counter": {
                "name": "synthetic",
                "version": "1",
                "encoding": "utf-8",
                "exact_for_encoding": False,
                "exact_for_client_model": False,
            },
            "rejected_count": 0,
        },
        "Diagnostics": [],
    }
    request = build_b1_context_pack_request(
        request_id="batch-b1-context-pack",
        context_pack=pack,
        source_binding=_source_binding(),
        producer_version="1.0.0",
        validate_context_pack=lambda _value: None,
        created_at="2026-12-09T17:50:00Z",
    )
    return request, canonical_json_bytes(pack)


def _stage(root: Path, request, payload: bytes, index: int):
    request_dir = root / "requests"
    payload_dir = root / "payloads"
    request_dir.mkdir(exist_ok=True)
    payload_dir.mkdir(exist_ok=True)
    request_name = f"request-{index}.json"
    payload_name = f"payload-{index}.bin"
    (request_dir / request_name).write_text(
        json.dumps(request, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    (payload_dir / payload_name).write_bytes(payload)
    return {
        "request_file": f"requests/{request_name}",
        "payload_file": f"payloads/{payload_name}",
    }


def _tree_digest(root: Path):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_real_e1_e2_b1_adapters_run_in_one_offline_batch_preview(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def forbidden_github(*_args, **_kwargs):
        raise AssertionError("batch preview must not contact GitHub")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden_github)

    e1_request, e1_payload = _build_synthetic_e1(tmp_path)
    e2_index_request, e2_index_payload = _build_synthetic_e2_index(tmp_path)
    e2_result_request, e2_result_payload = _build_synthetic_e2_retrieval()
    b1_request, b1_payload = _build_synthetic_b1()

    root = tmp_path / "staged-capture"
    root.mkdir()
    items = [
        _stage(root, e1_request, e1_payload, 1),
        _stage(root, e2_index_request, e2_index_payload, 2),
        _stage(root, e2_result_request, e2_result_payload, 3),
        _stage(root, b1_request, b1_payload, 4),
    ]
    manifest = {
        "format": "sfra.memory.capture-preview-manifest.v1",
        "schema_version": 1,
        "artifacts": items,
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    before = _tree_digest(root)

    args = [
        "preview-batch",
        "--input-root", str(root),
        "--manifest-file", "manifest.json",
    ]
    assert cli.main(args) == 0
    first_output = capsys.readouterr()
    first_report = json.loads(first_output.out)
    assert first_output.err == ""

    assert cli.main(args) == 0
    second_output = capsys.readouterr()
    second_report = json.loads(second_output.out)

    assert first_report["format"] == "sfra.memory.capture-preview-batch.v1"
    assert first_report["artifact_count"] == 4
    assert first_report["artifact_kind_counts"] == {
        "b1_context_pack": 1,
        "e1_index_snapshot": 1,
        "e2_search_index": 1,
        "retrieval_result": 1,
    }
    assert first_report["batch_sha256"] == second_report["batch_sha256"]
    assert first_report["total_payload_bytes"] == (
        len(e1_payload) + len(e2_index_payload) + len(e2_result_payload) + len(b1_payload)
    )
    assert first_report["write_performed"] is False
    assert first_report["inbox_modified"] is False
    assert first_report["network_accessed"] is False

    output = first_output.out
    for forbidden in (
        "Synthetic source text only",
        "Synthetic source excerpt only",
        "node-synthetic-e2",
        "__synthetic__/source.md",
        "synthetic-fixture-only",
        "raw_text",
        "vault_ref",
    ):
        assert forbidden not in output
    assert "yeatu/obsidianGP" in output
    assert "sfra.memory.capture-preview-batch.v1" in output
    assert _tree_digest(root) == before
