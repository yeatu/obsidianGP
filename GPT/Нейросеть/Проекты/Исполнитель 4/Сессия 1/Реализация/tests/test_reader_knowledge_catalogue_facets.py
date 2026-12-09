from __future__ import annotations

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.reader import MemoryReadError, MemoryReader


BRANCH = "sfra-memory"
HEAD = "7" * 40
SOURCE_COMMIT = "8" * 40
CREATED_AT = "2026-12-09T19:50:00Z"
CATALOGUE = "memory/v1/catalogue/current.json"
TAXONOMY_PATH = "memory/v1/taxonomy/knowledge-catalogue-v1.json"


def _fixture_port(*, orphan_assignment: bool = False):
    taxonomy = {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "knowledge-catalogue",
        "version": 1,
        "status": "review",
        "facets": [{
            "facet_id": "lifecycle",
            "parent_id": None,
            "label": "Lifecycle",
            "definition": "Synthetic lifecycle marker for append-only assignment hydration.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{
                "value_id": "lifecycle.under_review",
                "label": "Under review",
            }],
            "applies_to": ["node"],
            "cardinality": "many",
        }],
    }
    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_raw)

    source = {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "commit_sha": SOURCE_COMMIT,
        "scope": "SFRA_TEST/knowledge-memory/",
        "path": "SFRA_TEST/knowledge-memory/synthetic-observation.md",
        "document_hash": "sha256:" + "a" * 64,
        "node_id": "node_knowledge_catalogue_fixture",
        "content_hash": "sha256:" + "a" * 64,
        "line_start": 1,
        "line_end": 4,
        "heading_path": ["Synthetic Knowledge Fixture"],
    }
    knowledge = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "knowledge_note",
        "created_at": CREATED_AT,
        "source": source,
        "body": {
            "label": "Synthetic Knowledge Fixture",
            "content": "Synthetic-only fixture; payload must remain outside metadata projections.",
        },
        # This immutable record intentionally has no assignment back-reference.
        "facet_assignments": [],
        "provenance": [],
        "supersedes": None,
    }
    knowledge["record_id"] = logical_record_id(knowledge, "record_id")

    assignment = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "node",
            "target_id": "node_missing_knowledge_target" if orphan_assignment else source["node_id"],
            "content_hash": source["content_hash"],
            "source_commit_sha": SOURCE_COMMIT,
        },
        "taxonomy": {
            "taxonomy_id": taxonomy["taxonomy_id"],
            "version": taxonomy["version"],
            "taxonomy_sha256": taxonomy_sha,
        },
        "facet_id": "lifecycle",
        "value": "lifecycle.under_review",
        "state": "proposed",
        "origin": "rule",
        "confidence": 0.99,
        "created_at": CREATED_AT,
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "evidence": [{
            "evidence_type": "rule",
            "reference": "synthetic-append-only-catalogue-test",
        }],
        "review": None,
    }
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")

    def add_object(files, value):
        raw = canonical_json_bytes(value)
        digest = content_digest(raw)
        files[f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"] = raw
        return digest

    files = {TAXONOMY_PATH: taxonomy_raw}
    knowledge_digest = add_object(files, knowledge)
    assignment_digest = add_object(files, assignment)
    files[CATALOGUE] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v1",
        "schema_version": 1,
        "generation": 2,
        "branch": BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": taxonomy["taxonomy_id"],
            "version": taxonomy["version"],
            "path": TAXONOMY_PATH,
            "sha256": taxonomy_sha,
            "status": "review",
        },
        "source_snapshots": [],
        "computation_artifacts": [],
        "knowledge_records": [knowledge_digest],
        "interaction_records": [],
        "facet_assignments": [assignment_digest],
        "event_head": {
            "sequence": 2,
            "event_id": "knowledge-catalogue-fixture",
            "event_sha256": "sha256:" + "b" * 64,
        },
        "updated_at": CREATED_AT,
    })

    class Port:
        def branch_head(self, branch=BRANCH):
            assert branch == BRANCH
            return HEAD

        def read_file(self, commit_sha, path):
            assert commit_sha == HEAD
            return files.get(path)

    return Port(), knowledge_digest


def test_knowledge_query_hydrates_later_catalogue_assignment_without_mutating_record():
    port, _knowledge_digest = _fixture_port()
    reader = MemoryReader(port)

    result = reader.query_knowledge_records(
        [{"facet_id": "lifecycle", "value": "lifecycle.under_review"}],
        states=("proposed",),
        commit_sha=HEAD,
    )

    assert result["memory_commit_sha"] == HEAD
    assert result["total_matches"] == 1
    item = result["results"][0]
    assert item["record"]["body"]["label"] == "Synthetic Knowledge Fixture"
    assert item["record"]["facet_assignments"] == []
    assert len(item["facet_assignments"]) == 1
    assert item["facet_assignments"][0]["facet_id"] == "lifecycle"
    assert item["facet_assignments"][0]["value"] == "lifecycle.under_review"
    assert item["facet_assignments"][0]["state"] == "proposed"


def test_knowledge_reader_fails_closed_on_orphaned_catalogue_assignment():
    port, _knowledge_digest = _fixture_port(orphan_assignment=True)

    with pytest.raises(MemoryReadError, match="missing knowledge record"):
        MemoryReader(port).list_knowledge_records(commit_sha=HEAD)
