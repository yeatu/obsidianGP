from __future__ import annotations

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.catalogue_index import INDEX_NODE_PATH_PREFIX, build_catalogue_indexes
import pytest

from sfra_memory.reader import MemoryReadError, MemoryReader


BRANCH = "sfra-memory"
HEAD = "c" * 40
SOURCE_COMMIT = "a" * 40
TAXONOMY_PATH = "memory/v1/taxonomy/unified-v2-query.json"
CATALOGUE_PATH = "memory/v1/catalogue/current.json"
FAMILIES = (
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
)


def _computation_artifact_schema() -> dict:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": [
            "format",
            "schema_version",
            "artifact_id",
            "artifact_kind",
            "created_at",
            "source_binding",
            "producer",
            "payload",
        ],
        "properties": {
            "format": {"const": "sfra.computation-artifact.v1"},
            "schema_version": {"const": 1},
            "artifact_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "artifact_kind": {
                "enum": [
                    "b1_context_pack",
                    "e1_index_snapshot",
                    "e2_search_index",
                    "retrieval_result",
                    "other",
                ]
            },
            "created_at": {"type": "string", "format": "date-time"},
            "source_binding": {
                "type": "object",
                "required": ["repository", "branch", "commit_sha", "scope"],
                "properties": {
                    "repository": {"type": "string"},
                    "branch": {"type": "string"},
                    "commit_sha": {"type": "string", "pattern": "^[0-9a-f]{40}$"},
                    "scope": {"type": "string"},
                    "snapshot_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                },
            },
            "producer": {
                "type": "object",
                "required": ["component", "version"],
                "properties": {
                    "component": {"type": "string"},
                    "version": {"type": "string"},
                    "schema_version": {"type": "integer"},
                },
            },
            "payload": {
                "type": "object",
                "required": ["media_type", "sha256", "byte_size", "parts"],
                "properties": {
                    "media_type": {"type": "string"},
                    "sha256": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                    "byte_size": {"type": "integer", "minimum": 1},
                    "parts": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "required": ["path", "sha256", "byte_size"],
                            "properties": {
                                "path": {"type": "string"},
                                "sha256": {
                                    "type": "string",
                                    "pattern": "^sha256:[0-9a-f]{64}$",
                                },
                                "byte_size": {"type": "integer", "minimum": 1},
                                "path_scheme": {"type": "string"},
                            },
                        },
                    },
                },
            },
            "node_refs": {"type": "array", "items": {"type": "object"}},
            "interaction_refs": {"type": "array", "items": {"type": "string"}},
        },
    }



class CandidateV2Port:
    """Exact-commit candidate-v2 fixture with no whole-tree enumeration API."""

    def __init__(self, records, assignments, taxonomy):
        self.files: dict[str, bytes] = {}
        self.reads: list[tuple[str, str]] = []
        self.taxonomy = taxonomy
        taxonomy_raw = canonical_json_bytes(taxonomy)
        taxonomy_digest = content_digest(taxonomy_raw)
        self.files[TAXONOMY_PATH] = taxonomy_raw

        # Exact-commit record schemas are part of the immutable memory snapshot;
        # the Reader must not silently fall back to package-local schemas.
        self.files["memory/v1/schemas/knowledge-record.schema.json"] = canonical_json_bytes({
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "record_kind", "created_at",
                "source", "body", "facet_assignments", "provenance", "record_id",
            ],
            "properties": {
                "format": {"const": "sfra.knowledge-record.v1"},
                "schema_version": {"const": 1},
                "record_kind": {"enum": ["knowledge_note", "entity", "relation", "note"]},
                "created_at": {"type": "string", "format": "date-time"},
                "source": {"type": ["object", "null"]},
                "body": {"type": "object"},
                "facet_assignments": {"type": "array"},
                "provenance": {"type": "array"},
                "record_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            },
        })
        self.files["memory/v1/schemas/computation-artifact.schema.json"] = (
            canonical_json_bytes(_computation_artifact_schema())
        )
        self.files["memory/v1/schemas/interaction-record.schema.json"] = canonical_json_bytes({
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "interaction_id", "session_id",
                "sequence", "capture_mode", "created_at", "participants",
                "entries", "state",
            ],
            "properties": {
                "format": {"const": "sfra.interaction-record.v1"},
                "schema_version": {"const": 1},
                "interaction_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                "session_id": {"type": "string"},
                "sequence": {"type": "integer", "minimum": 1},
                "capture_mode": {"enum": ["structured", "transcript", "mixed"]},
                "created_at": {"type": "string", "format": "date-time"},
                "participants": {"type": "array", "items": {"type": "object"}},
                "entries": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["entry_id", "entry_type", "created_at", "content"],
                        "properties": {
                            "entry_id": {"type": "string", "minLength": 1},
                            "entry_type": {"type": "string"},
                            "created_at": {"type": "string", "format": "date-time"},
                            "content": {"type": "string"},
                        },
                    },
                },
                "state": {"enum": ["open", "closed", "archived"]},
                "facet_assignments": {"type": "array"},
            },
        })

        family_values = {
            "knowledge_records": [],
            "interaction_records": [],
            "facet_assignments": [],
            "computation_artifacts": [],
        }
        for family, items in records.items():
            for record in items:
                raw = canonical_json_bytes(record)
                digest = content_digest(raw)
                family_values[family].append(digest)
                self._add_object(digest, raw)
        for assignment in assignments:
            raw = canonical_json_bytes(assignment)
            digest = content_digest(raw)
            family_values["facet_assignments"].append(digest)
            self._add_object(digest, raw)

        catalogue_indexes = {}
        for family in FAMILIES:
            ordered, membership, root_bytes = build_catalogue_indexes(
                family_values[family],
            )
            root_digest = content_digest(root_bytes)
            root_path = (
                f"memory/v1/catalogue/index-roots/{family}/sha256/"
                f"{root_digest.split(':', 1)[1]}.json"
            )
            self.files[root_path] = root_bytes
            catalogue_indexes[family] = {
                "count": len(family_values[family]),
                "path": root_path,
                "sha256": root_digest,
            }
            for tree in (ordered, membership):
                for node_digest, node_bytes in tree.nodes.items():
                    self.files[
                        INDEX_NODE_PATH_PREFIX
                        + node_digest.split(":", 1)[1]
                        + ".json"
                    ] = node_bytes

        self.files[CATALOGUE_PATH] = canonical_json_bytes({
            "format": "sfra.memory.catalogue.v2",
            "schema_version": 2,
            "generation": sum(len(items) for items in family_values.values()),
            "branch": BRANCH,
            "root": "memory/v1",
            "taxonomy": {
                "taxonomy_id": taxonomy["taxonomy_id"],
                "version": taxonomy["version"],
                "path": TAXONOMY_PATH,
                "sha256": taxonomy_digest,
                "status": taxonomy["status"],
            },
            "source_snapshots": [],
            "catalogue_indexes": catalogue_indexes,
            "event_head": None,
            "updated_at": None,
        })

    def _add_object(self, digest: str, raw: bytes) -> None:
        self.files[
            f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"
        ] = raw

    def branch_head(self, branch=BRANCH):
        assert branch == BRANCH
        return HEAD

    def read_file(self, commit_sha, path):
        assert commit_sha == HEAD
        self.reads.append((commit_sha, path))
        return self.files.get(path)

    def read_file_streaming(self, commit_sha, path):
        return self.read_file(commit_sha, path)


def _taxonomy():
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.unified-reader-v2",
        "version": 1,
        "status": "review",
        "facets": [
            {
                "facet_id": "knowledge.kind",
                "parent_id": None,
                "label": "Knowledge kind",
                "definition": "Synthetic knowledge classification.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "knowledge.kind.note", "label": "Note"}],
                "applies_to": ["node"],
                "cardinality": "many",
            },
            {
                "facet_id": "interaction.kind",
                "parent_id": None,
                "label": "Interaction kind",
                "definition": "Synthetic interaction classification.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "interaction.kind.retrieval", "label": "Retrieval"}],
                "applies_to": ["interaction"],
                "cardinality": "many",
            },
            {
                "facet_id": "artifact.kind",
                "parent_id": None,
                "label": "Artifact kind",
                "definition": "Synthetic artifact classification.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "artifact.kind.context", "label": "Context"}],
                "applies_to": ["artifact"],
                "cardinality": "many",
            },
        ],
    }


def _assignment(taxonomy, target, facet_id, value):
    assignment = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": target,
        "taxonomy": {
            "taxonomy_id": taxonomy["taxonomy_id"],
            "version": taxonomy["version"],
            "taxonomy_sha256": content_digest(canonical_json_bytes(taxonomy)),
        },
        "facet_id": facet_id,
        "value": value,
        "state": "proposed",
        "origin": "rule",
        "confidence": 0.99,
        "created_at": "2026-12-12T00:00:01Z",
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "evidence": [{"evidence_type": "rule", "reference": "synthetic-v2-reader"}],
        "review": None,
    }
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    return assignment


def _knowledge_record():
    source = {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "commit_sha": SOURCE_COMMIT,
        "scope": "SFRA_TEST/",
        "path": "SFRA_TEST/knowledge.md",
        "document_hash": "sha256:" + "1" * 64,
        "node_id": "node-v2-knowledge",
        "content_hash": "sha256:" + "1" * 64,
        "line_start": 1,
        "line_end": 2,
        "heading_path": ["Synthetic knowledge"],
    }
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "knowledge_note",
        "created_at": "2026-12-12T00:00:03Z",
        "source": source,
        "body": {"label": "V2 knowledge", "content": "Synthetic content."},
        "facet_assignments": [],
        "provenance": [],
        "supersedes": None,
    }
    record["record_id"] = logical_record_id(record, "record_id")
    return record


def _interaction_record(marker="one", created_at="2026-12-12T00:00:02Z", sequence=1):
    record = {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "session_id": f"session-{marker}",
        "sequence": sequence,
        "capture_mode": "structured",
        "created_at": created_at,
        "participants": [{"participant_id": "user", "role": "user"}],
        "entries": [],
        "summary": f"Synthetic interaction {marker}",
        "open_questions": [],
        "intents": [],
        "state": "open",
        "facet_assignments": [],
    }
    record["interaction_id"] = logical_record_id(record, "interaction_id")
    return record


def _artifact_record():
    record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-12T00:00:04Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": SOURCE_COMMIT,
            "scope": "SFRA_TEST/",
            "snapshot_id": "sha256:" + "2" * 64,
        },
        "producer": {"component": "B1", "version": "1.0.0"},
        "payload": {
            "media_type": "application/json",
            "sha256": "sha256:" + "3" * 64,
            "byte_size": 12,
            "parts": [{
                "path": "memory/v1/artifacts/chunks/5555555555555555555555555555555555555555555555555555555555555555.bin",
                "sha256": "sha256:" + "5" * 64,
                "byte_size": 12,
                "path_scheme": "flat-sha256-v1",
            }],
        },
        "node_refs": [{
            "node_id": "node-v2-artifact",
            "content_hash": "sha256:" + "4" * 64,
            "role": "included",
        }],
        "interaction_refs": [],
    }
    record["artifact_id"] = logical_record_id(record, "artifact_id")
    return record


def _mixed_v2_port():
    taxonomy = _taxonomy()
    knowledge = _knowledge_record()
    interaction = _interaction_record()
    artifact = _artifact_record()
    assignments = [
        _assignment(
            taxonomy,
            {
                "target_type": "node",
                "target_id": "node-v2-knowledge",
                "content_hash": "sha256:" + "1" * 64,
                "source_commit_sha": SOURCE_COMMIT,
            },
            "knowledge.kind",
            "knowledge.kind.note",
        ),
        _assignment(
            taxonomy,
            {
                "target_type": "interaction",
                "target_id": interaction["interaction_id"],
            },
            "interaction.kind",
            "interaction.kind.retrieval",
        ),
        _assignment(
            taxonomy,
            {
                "target_type": "artifact",
                "target_id": artifact["artifact_id"],
                "content_hash": artifact["payload"]["sha256"],
                "source_commit_sha": SOURCE_COMMIT,
            },
            "artifact.kind",
            "artifact.kind.context",
        ),
    ]
    port = CandidateV2Port(
        {
            "knowledge_records": [knowledge],
            "interaction_records": [interaction],
            "computation_artifacts": [artifact],
        },
        assignments,
        taxonomy,
    )
    return port, taxonomy, assignments


def test_candidate_v2_unified_query_reads_all_three_families_through_exact_pages():
    port, _taxonomy_value, _assignments = _mixed_v2_port()
    reader = MemoryReader(port)

    result = reader.query_memory_records(
        [
            {"facet_id": "knowledge.kind", "value": "knowledge.kind.note"},
            {"facet_id": "interaction.kind", "value": "interaction.kind.retrieval"},
            {"facet_id": "artifact.kind", "value": "artifact.kind.context"},
        ],
        mode="any",
        states=("proposed",),
        families=("knowledge", "interactions", "artifacts"),
        limit=10,
        commit_sha=HEAD,
    )

    assert result["memory_commit_sha"] == HEAD
    assert result["taxonomy_id"] == "sfra.unified-reader-v2"
    assert result["family_match_counts"] == {
        "knowledge": 1,
        "interactions": 1,
        "artifacts": 1,
    }
    assert result["total_matches"] == 3
    assert [item["family"] for item in result["results"]] == [
        "artifacts", "knowledge", "interactions"
    ]
    assert {sha for sha, _path in port.reads} == {HEAD}


def test_candidate_v2_interaction_query_paginates_across_128_reference_boundary(monkeypatch):
    taxonomy = _taxonomy()
    interactions = [
        _interaction_record(
            marker=f"item-{index}",
            created_at=f"2026-12-12T00:{index // 60:02d}:{index % 60:02d}Z",
            sequence=index + 1,
        )
        for index in range(130)
    ]
    assignments = [
        _assignment(
            taxonomy,
            {"target_type": "interaction", "target_id": record["interaction_id"]},
            "interaction.kind",
            "interaction.kind.retrieval",
        )
        for record in interactions
    ]
    port = CandidateV2Port(
        {
            "knowledge_records": [],
            "interaction_records": interactions,
            "computation_artifacts": [],
        },
        assignments,
        taxonomy,
    )
    reader = MemoryReader(port)
    original_read_page = reader.read_catalogue_page
    page_calls = []

    def track_page(family, **kwargs):
        page_calls.append((family, kwargs.get("cursor")))
        return original_read_page(family, **kwargs)

    monkeypatch.setattr(reader, "read_catalogue_page", track_page)
    result = reader.query_interactions(
        [{"facet_id": "interaction.kind", "value": "interaction.kind.retrieval"}],
        states=("proposed",),
        limit=5,
        commit_sha=HEAD,
    )

    assert result["total_matches"] == 130
    assert len(result["results"]) == 5
    assert [family for family, _cursor in page_calls].count("interaction_records") == 2
    assignment_page_calls = [
        cursor for family, cursor in page_calls if family == "facet_assignments"
    ]
    # Exactly one complete 130-reference assignment traversal: first page,
    # then one continuation page. Reopening the family root/sequence is not
    # allowed a second time inside the same single-family query.
    assert len(assignment_page_calls) == 2
    assert assignment_page_calls[0] is None
    assert assignment_page_calls[1] is not None
    assert all(sha == HEAD for sha, _path in port.reads)

def test_candidate_v2_knowledge_reader_rejects_unsupported_record_schema():
    taxonomy = _taxonomy()
    record = _knowledge_record()
    record["schema_version"] = 2
    record["record_id"] = logical_record_id(record, "record_id")
    port = CandidateV2Port(
        {
            "knowledge_records": [record],
            "interaction_records": [],
            "computation_artifacts": [],
        },
        [],
        taxonomy,
    )

    with pytest.raises(MemoryReadError, match="schema or logical identity"):
        MemoryReader(port).query_knowledge_records(
            [{"facet_id": "knowledge.kind", "value": "knowledge.kind.note"}],
            states=("proposed",),
            commit_sha=HEAD,
        )

