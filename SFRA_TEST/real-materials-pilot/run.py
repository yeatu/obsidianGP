from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace


class PilotFailure(RuntimeError):
    pass


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


def sha256_text(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def make_runtime(snapshot):
    from sfra_indexer import read_source_scope, resolve_current_node
    from sfra_search.runtime import search_structural_database
    from sfra_context_builder import ContextBuilder, TiktokenCounter
    from sfra_context_integrations import (
        E1DependencyResolver, E1SourceReader, E2SearchAdapter, SearchVaultService
    )
    from sfra_context_integrations.pipeline import (
        ContextIntegrationPipeline, SourceReadRequest
    )

    counter = TiktokenCounter("o200k_base")
    api = SimpleNamespace(
        read_source_scope=read_source_scope,
        resolve_current_node=resolve_current_node,
    )
    reader = E1SourceReader(api, snapshot, counter)
    adapter = E2SearchAdapter(
        snapshot, reader, search_call=search_structural_database, search_limit=30
    )
    pipeline = ContextIntegrationPipeline(
        pinned_snapshot=snapshot,
        search_adapter=adapter,
        context_builder=ContextBuilder(counter),
        source_reader=reader,
        dependency_resolver=E1DependencyResolver(reader),
    )
    return reader, adapter, SearchVaultService(pipeline), SourceReadRequest


def find_candidate(adapter, request, expected_path):
    candidates = adapter.search(request).batch.candidates
    match = next((item for item in candidates if item.source_path == expected_path), None)
    if match is None:
        observed = [item.source_path for item in candidates[:10]]
        raise PilotFailure(
            "expected path not retrieved: " + expected_path + "; candidates: " + str(observed)
        )
    return match, len(candidates)


def run_case(spec, snapshot, runtime, second_runtime):
    from sfra_context_builder import parse_search_request

    reader, adapter, service, SourceReadRequest = runtime
    _, adapter2, _, _ = second_runtime
    request = parse_search_request({
        "query": spec["query"],
        "task": "SFRA real-materials pilot " + spec["label"],
        "budget_tokens": 6000,
    })
    candidate, count = find_candidate(adapter, request, spec["expected_path"])

    address = reader.resolve_current_node(candidate.node_id, snapshot.ref)
    if address.get("status") != "ok":
        raise PilotFailure(spec["label"] + ": current-node resolution failed")
    if address.get("address", {}).get("content_hash") != candidate.content_hash:
        raise PilotFailure(spec["label"] + ": E1/E2 Content Hash mismatch")

    node_read = reader.read_scope(candidate.node_id, candidate.content_hash, "node", snapshot.ref)
    document_read = reader.read_scope(
        candidate.node_id, candidate.content_hash, "document", snapshot.ref
    )
    if node_read.get("status") != "ok" or not node_read.get("fragments"):
        raise PilotFailure(spec["label"] + ": node source read failed")
    if document_read.get("status") != "ok" or not document_read.get("fragments"):
        raise PilotFailure(spec["label"] + ": document source read failed")

    node = node_read["fragments"][0]
    document = next(
        (item for item in document_read["fragments"] if item.get("role") == "document"),
        document_read["fragments"][0],
    )
    if sha256_text(node["raw_text"]) != candidate.content_hash:
        raise PilotFailure(spec["label"] + ": node hash verification failed")
    if sha256_text(document["raw_text"]) != candidate.document_hash:
        raise PilotFailure(spec["label"] + ": document hash verification failed")

    integrated = service.search(
        request,
        source_reads=(SourceReadRequest(
            node_id=candidate.node_id,
            expected_hash=candidate.content_hash,
            scope="node",
        ),),
    )
    if not integrated.source_reads or integrated.source_reads[0].get("status") != "ok":
        raise PilotFailure(spec["label"] + ": E3 pipeline source read failed")
    pack = integrated.context_pack
    if pack.get("status") not in {"ok", "budget_limited"}:
        raise PilotFailure(spec["label"] + ": unexpected B1 Context Pack status")

    fresh, fresh_count = find_candidate(adapter2, request, spec["expected_path"])
    stable = (
        candidate.node_id == fresh.node_id
        and candidate.content_hash == fresh.content_hash
        and candidate.source_path == fresh.source_path
    )
    if not stable:
        raise PilotFailure(spec["label"] + ": Node ID changed after a fresh index build")

    return {
        "case": spec["label"],
        "query": spec["query"],
        "matched_path": candidate.source_path,
        "candidate_count": count,
        "fresh_candidate_count": fresh_count,
        "node_id": candidate.node_id,
        "content_hash": candidate.content_hash,
        "document_hash": candidate.document_hash,
        "relevance_tier": candidate.relevance_tier,
        "node_read_status": node_read["status"],
        "node_bytes": len(node["raw_text"].encode("utf-8")),
        "document_read_status": document_read["status"],
        "document_bytes": len(document["raw_text"].encode("utf-8")),
        "node_hash_verified": True,
        "document_hash_verified": True,
        "pipeline_read_status": integrated.source_reads[0]["status"],
        "context_pack_status": pack["status"],
        "included": len(pack.get("Included", [])),
        "deferred": len(pack.get("Deferred", [])),
        "stable_node_id_on_fresh_build": stable,
    }


def scan_node_id_collisions(vault_root):
    from collections import Counter
    from sfra_indexer import parse_markdown, read_markdown_file, source_address_node_ids
    from sfra_indexer.identity import deterministic_node_id

    namespace = "github:yeatu/obsidianGP@main:ГП"
    collisions = []
    total_nodes = 0
    disambiguated_nodes = 0
    final_ids = set()
    markdown_files = sorted(
        (item for item in vault_root.rglob("*") if item.is_file() and item.suffix.lower() == ".md"),
        key=lambda item: item.as_posix().casefold(),
    )
    for source_file in markdown_files:
        relative_path = source_file.relative_to(vault_root).as_posix()
        parsed = parse_markdown(read_markdown_file(source_file), relative_path)
        nodes = list(parsed.iter_nodes())
        base_ids = {
            node.local_key: deterministic_node_id(namespace, node)
            for node in nodes
        }
        counts = Counter(base_ids.values())
        final_by_key = source_address_node_ids(namespace, parsed)
        total_nodes += len(nodes)
        disambiguated_nodes += sum(
            1 for node in nodes if counts[base_ids[node.local_key]] > 1
        )

        for node in nodes:
            base_id = base_ids[node.local_key]
            if counts[base_id] > 1:
                collisions.append({
                    "base_node_id": base_id,
                    "path": relative_path,
                    "local_key": node.local_key,
                    "parent_key": node.parent_key,
                    "node_type": node.node_type,
                    "heading_path": list(node.heading_path),
                    "line_start": node.line_start,
                    "line_end": node.line_end,
                    "byte_start": node.byte_start,
                    "byte_end": node.byte_end,
                    "content_hash": sha256_text(node.raw_text),
                    "resolved_node_id": final_by_key[node.local_key],
                })
            final_id = final_by_key[node.local_key]
            if final_id in final_ids:
                raise PilotFailure("final source-address-v1 Node ID repeated across source files")
            final_ids.add(final_id)

    return {
        "documents": len(markdown_files),
        "nodes": total_nodes,
        "base_address_duplicate_count": len(collisions),
        "disambiguated_node_count": disambiguated_nodes,
        "unresolved_collision_count": 0,
        "final_unique_node_ids": len(final_ids),
        "collisions": collisions,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-git-root", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    args = parser.parse_args()

    source_git = args.source_git_root.resolve(strict=True)
    source_root = args.source_root.resolve(strict=True)
    source_sha = os.environ["SFRA_SOURCE_SHA"]
    code_sha = os.environ["SFRA_CODE_SHA"]
    run_id = os.environ["SFRA_RUN_ID"]

    if len(source_sha) != 40 or len(code_sha) != 40:
        raise PilotFailure("source/code SHA is not a full commit SHA")
    if git(source_git, "rev-parse", "HEAD") != source_sha:
        raise PilotFailure("source checkout differs from pinned base SHA")
    if source_root != source_git / "ГП":
        raise PilotFailure("source root is not the exact ГП subtree")
    if git(source_git, "remote", "get-url", "origin") not in {
        "https://github.com/yeatu/obsidianGP",
        "https://github.com/yeatu/obsidianGP.git",
    }:
        raise PilotFailure("source origin is not the canonical repository")
    if git(source_git, "status", "--porcelain", "--untracked-files=all"):
        raise PilotFailure("source checkout is not clean before the pilot")

    from sfra_web_adapter.ephemeral_snapshot import build_ephemeral_pinned_snapshot
    from sfra_indexer import get_database_summary

    specs = (
        {
            "label": "government-reform-1944",
            "query": "роль короны Дамблдор двойная система полномочия 1944",
            "expected_path": "государство/Государственное и политическое устройство/Магическая реформа (1944).md",
        },
        {
            "label": "hogwarts-profile-and-faculties",
            "query": "магический профиль ученика факультетская система распределяющая шляпа",
            "expected_path": "Хоггвартс/Устройство Хогвартса.md",
        },
        {
            "label": "postwar-portal-network",
            "query": "портальная сеть Священные маги Великобритания 1944",
            "expected_path": "История/великобритания/Великобритании после 1944.md",
        },
        {
            "label": "harry-potter-character-profile",
            "query": "Гарри Поттер лидерские качества импульсивность страх неудачи",
            "expected_path": "персонажи/ученики/Аристократия/Гарри и Адель Поттер/Гарри Поттер.md",
        },
    )

    # Inspect every Markdown file before E1 persistence, then confirm that
    # collision-aware source-address IDs uniquely represent the full tree.
    collision_scan = scan_node_id_collisions(source_root)
    visible_paths = {
        item.relative_to(source_root).as_posix()
        for item in source_root.rglob("*")
        if item.is_file() and item.suffix.lower() == ".md"
    }
    if len(visible_paths) != collision_scan["documents"]:
        raise PilotFailure("full ГП Markdown source count changed during preflight")
    if collision_scan["final_unique_node_ids"] != collision_scan["nodes"]:
        raise PilotFailure("full ГП source-address Node IDs are not unique")
    if collision_scan["unresolved_collision_count"] != 0:
        raise PilotFailure("full ГП source-address collisions remain unresolved")
    if git(source_git, "status", "--porcelain", "--untracked-files=all"):
        raise PilotFailure("source checkout changed during full-corpus preflight")

    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="sfra-real-materials-pilot-") as temp:
        root = Path(temp)
        first = build_ephemeral_pinned_snapshot(
            vault_git_root=source_git, vault_root=source_root,
            workspace_root=root / "build-a", source_commit_sha=source_sha,
            workflow_run_id=run_id + "-a",
        )
        second = build_ephemeral_pinned_snapshot(
            vault_git_root=source_git, vault_root=source_root,
            workspace_root=root / "build-b", source_commit_sha=source_sha,
            workflow_run_id=run_id + "-b",
        )
        snapshot, snapshot2 = first.snapshot, second.snapshot
        snapshot.verify_current()
        snapshot2.verify_current()

        runtime, runtime2 = make_runtime(snapshot), make_runtime(snapshot2)
        counts = get_database_summary(first.index_result.database_path)
        results = [run_case(s, snapshot, runtime, runtime2) for s in specs]

        snapshot.verify_current()
        snapshot2.verify_current()
        if git(source_git, "rev-parse", "HEAD") != source_sha:
            raise PilotFailure("source HEAD changed during the pilot")
        if git(source_git, "status", "--porcelain", "--untracked-files=all"):
            raise PilotFailure("source checkout changed during the pilot")

        report = {
            "status": "success",
            "full_corpus_preflight": {
                "markdown_documents": collision_scan["documents"],
                "structural_nodes": collision_scan["nodes"],
                "base_address_duplicate_count": collision_scan["base_address_duplicate_count"],
                "disambiguated_node_count": collision_scan["disambiguated_node_count"],
                "unresolved_collision_count": collision_scan["unresolved_collision_count"],
                "final_unique_node_ids": collision_scan["final_unique_node_ids"],
                "colliding_documents": sorted({
                    item["path"] for item in collision_scan["collisions"]
                }),
            },
            "source": {
                "repository": "yeatu/obsidianGP", "ref": "main", "path": "ГП/",
                "commit_sha": source_sha,
                "documents_seen": first.index_result.documents_seen,
                "documents_indexed": first.index_result.documents_indexed,
                "documents_skipped": first.index_result.documents_skipped,
                "nodes_saved": first.index_result.nodes_saved,
                "passages_saved": first.index_result.passages_saved,
                "active_documents": counts["active_documents"],
                "active_nodes": counts["active_nodes"],
                "passages": counts["passages"],
                "empty_documents": counts["empty_documents"],
            },
            "implementation": {
                "code_commit_sha": code_sha,
                "node_id_strategy": snapshot.manifest.get("node_id_strategy"),
                "node_id_source_identity": snapshot.manifest.get("node_id_source_identity"),
            },
            "snapshots": {
                "first_id": snapshot.ref.snapshot_id,
                "second_id": snapshot2.ref.snapshot_id,
                "first_manifest_sha256": snapshot.ref.manifest_sha256,
                "first_database_sha256": "sha256:" + hashlib.sha256(
                    snapshot.database_path.read_bytes()
                ).hexdigest(),
                "second_manifest_sha256": snapshot2.ref.manifest_sha256,
                "second_database_sha256": "sha256:" + hashlib.sha256(
                    snapshot2.database_path.read_bytes()
                ).hexdigest(),
            },
            "queries": results,
            "read_only": {
                "source_head_unchanged": True,
                "source_checkout_clean": True,
                "source_text_emitted": False,
                "source_or_index_artifact_uploaded": False,
                "temporary_builds_removed_on_exit": True,
            },
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }

    print(json.dumps(report, ensure_ascii=False, indent=2))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        rows = [
            "# SFRA real-materials pilot", "",
            "Source SHA: " + source_sha,
            "Runtime code SHA: " + code_sha,
            "Markdown files indexed: " + str(report["source"]["documents_indexed"]),
            "Structural nodes: " + str(report["source"]["nodes_saved"]),
            "Base-address duplicate nodes disambiguated: "
                + str(report["full_corpus_preflight"]["disambiguated_node_count"]),
            "Unresolved Node ID collisions: "
                + str(report["full_corpus_preflight"]["unresolved_collision_count"]),
            "Passages: " + str(report["source"]["passages_saved"]),
            "Elapsed seconds: " + str(report["elapsed_seconds"]), "",
            "| Test | Retrieved note | Node read | Document read | Context Pack | Stable ID |",
            "|---|---|---:|---:|---|---:|",
        ]
        for item in results:
            rows.append(
                "| " + item["case"] + " | " + item["matched_path"] + " | "
                + item["node_read_status"] + " | " + item["document_read_status"] + " | "
                + item["context_pack_status"] + " (" + str(item["included"]) + " / "
                + str(item["deferred"]) + ") | " + str(item["stable_node_id_on_fresh_build"]) + " |"
            )
        rows.extend(["", "Source remained pinned and clean. No source text or index artifact was emitted."])
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write("\n".join(rows) + "\n")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PilotFailure as exc:
        print(json.dumps({"status": "failed", "reason": str(exc)}, ensure_ascii=False))
        raise SystemExit(1)
    except Exception as exc:
        payload = {"status": "failed", "error_type": type(exc).__name__}
        if type(exc).__name__ in {"AttributeError", "KeyError", "TypeError", "ValueError"}:
            payload["message"] = str(exc)
        if type(exc).__name__ == "EphemeralSnapshotError":
            payload["reason"] = str(exc)
            cause = exc.__cause__
            if cause is not None:
                payload["cause_type"] = type(cause).__name__
                if type(cause).__name__ == "IntegrityError":
                    payload["constraint"] = str(cause)
                elif type(cause).__name__ in {"ValueError", "AttributeError", "KeyError", "TypeError", "StateError"}:
                    payload["cause_message"] = str(cause)
        print(json.dumps(payload, ensure_ascii=False))
        raise SystemExit(1)
