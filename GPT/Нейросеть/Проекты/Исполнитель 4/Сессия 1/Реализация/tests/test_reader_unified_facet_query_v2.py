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


class CandidateV2Port:
    """Exact-commit candidate-v2 fixture with no whole-tree enumeration API."""

    def __init__(self, records, assignments, taxonomy):
        self.files: dict[str, bytes] = {}
        self.reads: list[tuple[str, str]] = []
        self.taxonomy = taxonomy
        taxonomy_raw = canonical_json_bytes(taxonomy)
        taxonomy_digest = content_digest(taxonomy_raw)
        self.files[TAXONOMY_PATH] = taxonomy_raw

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
            "parts": [],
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


def _mixed_v2_port(extra_interaction_assignments=0):
    taxonomy = _taxonomy()
    knowledge = _knowledge_record()
    interaction = _interaction_record()
    artifact = _artifact_record()
    if type(extra_interaction_assignments) is not int or extra_interaction_assignments < 0:
        raise ValueError("extra interaction assignments must be a non-negative integer")
    if extra_interaction_assignments:
        # Keep the query's selected retrieval value unique while adding enough
        # valid, non-matching assignments to cross the 128-entry root page.
        taxonomy["facets"][1]["values"].append({
            "value_id": "interaction.kind.background",
            "label": "Background",
        })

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
    interactions = [interaction]
    for index in range(extra_interaction_assignments):
        background = _interaction_record(
            marker=f"background-{index}",
            created_at=f"2026-12-12T00:{(index // 60) % 60:02d}:{index % 60:02d}Z",
            sequence=index + 2,
        )
        interactions.append(background)
        assignments.append(
            _assignment(
                taxonomy,
                {"target_type": "interaction", "target_id": background["interaction_id"]},
                "interaction.kind",
                "interaction.kind.background",
            )
        )
    port = CandidateV2Port(
        {
            "knowledge_records": [knowledge],
            "interaction_records": interactions,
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




def test_candidate_v2_unified_query_reuses_one_validated_assignment_stream(monkeypatch):
    port, _taxonomy_value, assignments = _mixed_v2_port(extra_interaction_assignments=130)
    reader = MemoryReader(port)
    expected_assignment_digests = {
        content_digest(canonical_json_bytes(assignment))
        for assignment in assignments
    }

    original_read_page = reader.read_catalogue_page
    page_calls = []

    def tracked_read_page(family, *, cursor=None, limit=128, commit_sha=None):
        page_calls.append((family, cursor, commit_sha))
        return original_read_page(
            family,
            cursor=cursor,
            limit=limit,
            commit_sha=commit_sha,
        )

    monkeypatch.setattr(reader, "read_catalogue_page", tracked_read_page)

    original_load_object = reader._load_v2_catalogue_object
    assignment_loads = []

    def tracked_load_object(head, object_sha256, *, label):
        if object_sha256 in expected_assignment_digests:
            assignment_loads.append((head, object_sha256, label))
        return original_load_object(
            head,
            object_sha256,
            label=label,
        )

    monkeypatch.setattr(reader, "_load_v2_catalogue_object", tracked_load_object)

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
    assert result["family_match_counts"] == {
        "knowledge": 1,
        "interactions": 1,
        "artifacts": 1,
    }
    assert result["total_matches"] == 3
    assert [item["family"] for item in result["results"]] == [
        "artifacts",
        "knowledge",
        "interactions",
    ]

    # The unified query validates the complete assignment family once, then
    # shares the immutable validated objects with all three private family
    # query helpers. They must not restart B+ pagination or rehydrate copies.
    assignment_page_calls = [
        (cursor, commit_sha)
        for family, cursor, commit_sha in page_calls
        if family == "facet_assignments"
    ]
    # 133 unique assignments require two 128-entry pages, but the
    # unified query must traverse those pages once in total, not once per
    # selected record family.
    assert len(assignment_page_calls) == 2
    assert assignment_page_calls[0] == (None, HEAD)
    assert assignment_page_calls[1][0] is not None
    assert all(commit_sha == HEAD for _cursor, commit_sha in assignment_page_calls)
    assert len(expected_assignment_digests) == 133
    assert len(assignment_loads) == len(expected_assignment_digests)
    assert {digest for _head, digest, _label in assignment_loads} == (
        expected_assignment_digests
    )
    assert all(head == HEAD for head, _digest, _label in assignment_loads)
    assert all(commit_sha == HEAD for _family, _cursor, commit_sha in page_calls)
    assert all(commit_sha == HEAD for commit_sha, _path in port.reads)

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

