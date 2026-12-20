from __future__ import annotations

import os

from sfra_indexer import create_state_snapshot, index_vault, verify_state_directory
from sfra_search.runtime import search_structural_database
from sfra_search.structural import get_source_node
from sfra_context_builder import ContextBuilder
from sfra_context_builder.validation import validate_context_pack

from sfra_memory.canonical import canonical_json_bytes
from sfra_memory.capture import (
    build_b1_context_pack_request,
    build_e1_index_snapshot_request,
    build_e2_index_snapshot_request,
    build_e2_retrieval_result_request,
    preview_computation_artifact_batch,
    write_computation_artifact_to_inbox,
)


class SyntheticWordCounter:
    def count(self, text: str) -> int:
        return len(text.split())

    def metadata(self):
        return {
            "name": "synthetic-word-counter",
            "version": "1",
            "encoding": "whitespace",
            "exact_for_encoding": True,
            "exact_for_client_model": False,
        }


def test_real_e1_e2_b1_producer_apis_feed_the_capture_preview(tmp_path):
    created_at = "2026-12-09T18:00:00Z"
    source_commit = os.environ.get("SFRA_SOURCE_COMMIT_SHA", "a" * 40)
    assert len(source_commit) == 40
    assert all(char in "0123456789abcdef" for char in source_commit)

    # E1's real indexer and state verifier see only a disposable synthetic tree.
    vault = tmp_path / "synthetic-vault"
    vault.mkdir()
    (vault / "Synthetic.md").write_text(
        "# Synthetic Archive\n\n"
        "The synthetic dragon protects the crystal archive above the northern sea.\n",
        encoding="utf-8",
    )
    e1_work = tmp_path / "e1-working-index"
    indexed = index_vault(vault, e1_work)
    e1_state = tmp_path / "e1-state"
    e1_manifest = create_state_snapshot(
        indexed.database_path,
        e1_state,
        source_repository="yeatu/obsidianGP",
        vault_ref="executor-1/sfra-synthetic-capture-test",
        vault_commit_sha="b" * 40,
        workflow_run_id="synthetic-producer-integration",
    )
    assert verify_state_directory(e1_state) == e1_manifest

    source_binding = {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "commit_sha": source_commit,
        "scope": "ГП/",
    }
    e1_request, e1_payload = build_e1_index_snapshot_request(
        request_id="producer-integration-e1",
        state_dir=e1_state,
        source_binding=source_binding,
        verify_state=verify_state_directory,
        created_at=created_at,
    )

    # E2 imports the exact E1 snapshot, runs its one-shot search, validates the
    # disposable FTS database, and exports a temporary SQLite snapshot.
    e2_snapshot_path = tmp_path / "e2-search-index.sqlite3"
    e2_report = search_structural_database(
        e1_state / "state" / "structure.sqlite3",
        "synthetic dragon crystal archive northern sea",
        limit=10,
        snapshot_output=e2_snapshot_path,
    )
    assert e2_report["integrity"]["ok"] is True
    hits = e2_report["search"]["results"]
    assert hits, "E2 must find the synthetic fixture text"
    exact_hit = hits[0]
    source_node = get_source_node(
        e1_state / "state" / "structure.sqlite3",
        exact_hit["node_id"],
        exact_hit["content_hash"],
    )
    assert source_node is not None
    assert "synthetic dragon" in source_node["raw_text"]

    e2_snapshot_bytes = e2_snapshot_path.read_bytes()
    e2_index_request = build_e2_index_snapshot_request(
        request_id="producer-integration-e2-index",
        snapshot_bytes=e2_snapshot_bytes,
        source_binding=source_binding,
        producer_version="0.1.0",
        created_at=created_at,
    )
    e2_result_request = build_e2_retrieval_result_request(
        request_id="producer-integration-e2-result",
        search_report=e2_report,
        source_binding=source_binding,
        producer_version="0.1.0",
        created_at=created_at,
    )
    e2_result_payload = canonical_json_bytes(e2_report)

    # B1 receives the E2 hit and exact-source result via Node ID + Content Hash.
    candidate = {
        "node_id": source_node["node_id"],
        "source_path": source_node["source_path"],
        "heading_path": source_node["heading_path"],
        "line_start": source_node["line_start"],
        "line_end": source_node["line_end"],
        "content_hash": source_node["content_hash"],
        "raw_text": source_node["raw_text"],
        "match_type": "exact",
        "relevance": {"tier": 2, "bm25": -1.0},
        "match_reasons": ["synthetic_producer_integration"],
        "signals": {},
        "matched_focus_ids": [],
        "preservation": "normal",
        "required_with": [],
        "parent_context_required": False,
        "document_hash": source_node["document_hash"],
    }
    pack = ContextBuilder(SyntheticWordCounter()).build(
        {
            "query": e2_report["search"]["query"],
            "budget_tokens": 1000,
            "known": [],
            "focus": [],
        },
        {
            "complete": True,
            "inspected_count": 1,
            "truncated_by_limit": False,
            "candidates": [candidate],
        },
    )
    validate_context_pack(pack)
    assert pack["Included"]
    assert pack["Included"][0]["node_id"] == exact_hit["node_id"]

    b1_request = build_b1_context_pack_request(
        request_id="producer-integration-b1",
        context_pack=pack,
        source_binding=source_binding,
        producer_version="0.1.0",
        validate_context_pack=validate_context_pack,
        created_at=created_at,
    )
    b1_payload = canonical_json_bytes(pack)

    artifacts = [
        (e1_request, e1_payload),
        (e2_index_request, e2_snapshot_bytes),
        (e2_result_request, e2_result_payload),
        (b1_request, b1_payload),
    ]
    preview = preview_computation_artifact_batch(artifacts)

    assert preview["artifact_count"] == 4
    assert preview["artifact_kind_counts"] == {
        "b1_context_pack": 1,
        "e1_index_snapshot": 1,
        "e2_search_index": 1,
        "retrieval_result": 1,
    }
    assert preview["total_payload_bytes"] == sum(len(payload) for _, payload in artifacts)
    assert preview["write_performed"] is False
    assert preview["inbox_modified"] is False
    assert preview["network_accessed"] is False

    # Stage only after the whole batch preview succeeds; no GitHub write occurs.
    inbox = tmp_path / "inbox" / "v1"
    written = [
        write_computation_artifact_to_inbox(inbox, request, payload)
        for request, payload in artifacts
    ]
    assert len(written) == 4
    assert all(request_path.is_file() and payload_path.is_file() for request_path, payload_path in written)
    assert {request_path.stem for request_path, _ in written} == {
        "producer-integration-e1",
        "producer-integration-e2-index",
        "producer-integration-e2-result",
        "producer-integration-b1",
    }


def test_local_capture_producers_cli_previews_then_stages_and_submits_separately(
    tmp_path, monkeypatch, capsys
):
    import json
    from sfra_memory import cli
    import sfra_context_builder

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def forbidden_github(*_args, **_kwargs):
        raise AssertionError("local producer capture must not contact GitHub")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden_github)
    monkeypatch.setattr(sfra_context_builder, "TiktokenCounter", SyntheticWordCounter)

    producer_errors = []
    original_build_capture_from_producers = cli.build_capture_from_producers

    def capture_producer_error(*args, **kwargs):
        try:
            return original_build_capture_from_producers(*args, **kwargs)
        except Exception as exc:
            producer_errors.append(exc)
            raise

    monkeypatch.setattr(cli, "build_capture_from_producers", capture_producer_error)

    stage_errors = []
    original_stage_capture_bundle = cli.stage_capture_bundle

    def capture_stage_error(*args, **kwargs):
        try:
            return original_stage_capture_bundle(*args, **kwargs)
        except Exception as exc:
            stage_errors.append(exc)
            raise

    monkeypatch.setattr(cli, "stage_capture_bundle", capture_stage_error)

    vault = tmp_path / "local-synthetic-vault"
    vault.mkdir()
    (vault / "Synthetic.md").write_text(
        "# Local Capture\n\n"
        "A synthetic cartographer mapped the violet glass observatory.\n",
        encoding="utf-8",
    )
    indexed = index_vault(vault, tmp_path / "local-e1-index")
    e1_state = tmp_path / "local-e1-state"
    create_state_snapshot(
        indexed.database_path,
        e1_state,
        source_repository="yeatu/obsidianGP",
        vault_ref="executor-1/sfra-local-capture-cli",
        vault_commit_sha="d" * 40,
        workflow_run_id="synthetic-local-capture",
    )
    source_sha = os.environ.get("SFRA_SOURCE_COMMIT_SHA", "a" * 40)
    base_args = [
        "capture-producers",
        "--e1-state-dir", str(e1_state),
        "--e2-source-db", str(e1_state / "state" / "structure.sqlite3"),
        "--query", "synthetic cartographer violet observatory",
        "--source-commit", source_sha,
        "--request-prefix", "local-cli-capture",
        "--budget-tokens", "2048",
        "--limit", "10",
    ]

    # Default mode only computes a redacted preview and leaves no bundle behind.
    preview_exit = cli.main(base_args)
    preview_output = capsys.readouterr()
    assert preview_exit == 0, (
        f"producer capture failed: {type(producer_errors[-1]).__name__}: {producer_errors[-1]}"
        if producer_errors
        else preview_output.err
    )
    preview = json.loads(preview_output.out)
    assert preview["artifact_count"] == 4
    assert preview["write_performed"] is False
    assert preview["bundle_staged"] is False
    assert preview["network_accessed"] is False
    assert preview_output.err == ""

    # Staging is a separate, explicit local file operation.
    bundle = tmp_path / "prepared-local-bundle"
    stage_exit = cli.main(base_args + ["--stage-dir", str(bundle)])
    stage_output = capsys.readouterr()
    assert stage_exit == 0, (
        f"stage failed: {type(stage_errors[-1]).__name__}: {stage_errors[-1]}"
        if stage_errors
        else stage_output.err
    )
    staged = json.loads(stage_output.out)
    assert staged["bundle_staged"] is True
    assert staged["stage_files_written"] is True
    assert staged["github_push_performed"] is False
    assert (bundle / "capture-manifest.json").is_file()

    # Submit only appends to a local inbox. It still performs no GitHub call.
    inbox = tmp_path / "repo-checkout" / "inbox" / "v1"
    submit_exit = cli.main([
        "submit-bundle",
        "--bundle-root", str(bundle),
        "--inbox-root", str(inbox),
    ])
    submit_output = capsys.readouterr()
    assert submit_exit == 0
    submitted = json.loads(submit_output.out)
    assert submitted["requests_added"] == 4
    assert submitted["network_accessed"] is False
    assert submitted["github_push_performed"] is False

    # The bundle manifest can be previewed again after staging and after submit.
    preview_batch_exit = cli.main([
        "preview-batch",
        "--input-root", str(bundle),
        "--manifest-file", "capture-manifest.json",
    ])
    preview_batch_output = capsys.readouterr()
    assert preview_batch_exit == 0
    assert json.loads(preview_batch_output.out)["artifact_count"] == 4

    replay_exit = cli.main([
        "submit-bundle",
        "--bundle-root", str(bundle),
        "--inbox-root", str(inbox),
    ])
    replay_output = capsys.readouterr()
    assert replay_exit == 0
    assert json.loads(replay_output.out)["idempotent_replays"] == 4
