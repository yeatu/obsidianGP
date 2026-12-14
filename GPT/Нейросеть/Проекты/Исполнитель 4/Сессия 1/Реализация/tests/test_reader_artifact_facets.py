from __future__ import annotations

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.reader import MemoryReadError, MemoryReader


BRANCH = "sfra-memory"
HEAD = "2" * 40
CATALOGUE = "memory/v1/catalogue/current.json"
SOURCE_COMMIT = "a" * 40
SNAPSHOT_B1 = "sha256:" + "d" * 64
NODE_B1_HASH = "sha256:" + "e" * 64
INTERACTION_REF = "sha256:" + "f" * 64


def _taxonomy():
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "artifact-demo",
        "version": 1,
        "status": "active",
        "facets": [
            {
                "facet_id": "artifact.domain",
                "parent_id": None,
                "label": "Artifact domain",
                "definition": "Top-level computation artifact domain.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [
                    {"value_id": "artifact.domain.search", "label": "Search"},
                    {"value_id": "artifact.domain.context", "label": "Context"},
                ],
                "applies_to": ["artifact"],
                "cardinality": "many",
            },
            {
                "facet_id": "artifact.domain.context.detail",
                "parent_id": "artifact.domain",
                "label": "Context detail",
                "definition": "A context-specific artifact subtype.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [
                    {"value_id": "artifact.context.detail.index", "label": "Index context"}
                ],
                "applies_to": ["artifact"],
                "cardinality": "many",
            },
        ],
    }


def _artifact(kind, component, version, node_id, node_hash, snapshot_id, refs=()):
    record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": kind,
        "created_at": "2026-12-09T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": SOURCE_COMMIT,
            "scope": "ГП/",
            "snapshot_id": snapshot_id,
        },
        "producer": {"component": component, "version": version},
        "payload": {
            "media_type": "application/json",
            "sha256": "sha256:" + "1" * 64,
            "byte_size": 12,
            "parts": [],
        },
        "node_refs": [{
            "node_id": node_id,
            "content_hash": node_hash,
            "role": "included",
        }],
        "interaction_refs": list(refs),
    }
    record["artifact_id"] = logical_record_id(record, "artifact_id")
    raw = canonical_json_bytes(record)
    return record, content_digest(raw), raw


def _assignment(
    taxonomy,
    artifact,
    facet_id,
    value,
    state,
    marker,
    *,
    valid_from=None,
    valid_until=None,
):
    assignment = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "artifact",
            "target_id": artifact["artifact_id"],
            "content_hash": artifact["payload"]["sha256"],
            "source_commit_sha": SOURCE_COMMIT,
        },
        "taxonomy": {
            "taxonomy_id": taxonomy["taxonomy_id"],
            "version": taxonomy["version"],
            "taxonomy_sha256": content_digest(canonical_json_bytes(taxonomy)),
        },
        "facet_id": facet_id,
        "value": value,
        "state": state,
        "origin": "reviewer" if state == "confirmed" else "model",
        "confidence": 1.0 if state == "confirmed" else 0.8,
        "created_at": "2026-12-09T12:00:00Z",
        "valid_from": valid_from,
        "valid_until": valid_until,
        "supersedes": None,
        "evidence": [{
            "evidence_type": "human_review" if state == "confirmed" else "rule",
            "reference": marker,
        }],
        "review": (
            {
                "reviewer": "owner",
                "reviewed_at": "2026-12-09T12:00:00Z",
                "outcome": "confirmed",
            }
            if state == "confirmed"
            else None
        ),
    }
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    raw = canonical_json_bytes(assignment)
    return assignment, content_digest(raw), raw


class ArtifactFacetPort:
    def __init__(
        self,
        *,
        orphan_assignment=False,
        mismatched_artifact_content=False,
        b1_valid_from=None,
        b1_valid_until=None,
    ):
        self.files = {}
        taxonomy = _taxonomy()
        taxonomy_raw = canonical_json_bytes(taxonomy)
        taxonomy_digest = content_digest(taxonomy_raw)
        taxonomy_path = "memory/v1/taxonomy/artifact-demo-v1.json"
        self.files[taxonomy_path] = taxonomy_raw

        b1, b1_digest, b1_raw = _artifact(
            "b1_context_pack",
            "B1",
            "1.0.0",
            "node-b1-context",
            NODE_B1_HASH,
            SNAPSHOT_B1,
            [INTERACTION_REF],
        )
        e2, e2_digest, e2_raw = _artifact(
            "e2_search_index",
            "E2",
            "0.1.0",
            "node-e2-index",
            "sha256:" + "2" * 64,
            "sha256:" + "3" * 64,
        )
        self.files[
            f"memory/v1/objects/sha256/{b1_digest.split(':', 1)[1]}.json"
        ] = b1_raw
        self.files[
            f"memory/v1/objects/sha256/{e2_digest.split(':', 1)[1]}.json"
        ] = e2_raw

        b1_assignment, b1_assignment_digest, b1_assignment_raw = _assignment(
            taxonomy,
            b1,
            "artifact.domain.context.detail",
            "artifact.context.detail.index",
            "confirmed",
            "b1-confirmed",
            valid_from=b1_valid_from,
            valid_until=b1_valid_until,
        )
        e2_assignment, e2_assignment_digest, e2_assignment_raw = _assignment(
            taxonomy,
            e2,
            "artifact.domain",
            "artifact.domain.search",
            "proposed",
            "e2-proposed",
        )
        for digest, raw in (
            (b1_assignment_digest, b1_assignment_raw),
            (e2_assignment_digest, e2_assignment_raw),
        ):
            self.files[f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"] = raw

        facet_digests = [b1_assignment_digest, e2_assignment_digest]
        if mismatched_artifact_content:
            malformed = dict(b1_assignment)
            malformed["target"] = dict(malformed["target"])
            malformed["target"]["content_hash"] = "sha256:" + "9" * 64
            malformed.pop("assignment_id")
            malformed["assignment_id"] = logical_record_id(malformed, "assignment_id")
            malformed_raw = canonical_json_bytes(malformed)
            malformed_digest = content_digest(malformed_raw)
            self.files[
                f"memory/v1/objects/sha256/{malformed_digest.split(':', 1)[1]}.json"
            ] = malformed_raw
            facet_digests.append(malformed_digest)
        if orphan_assignment:
            orphan = dict(e2_assignment)
            orphan["target"] = dict(orphan["target"])
            orphan["target"]["target_id"] = "sha256:" + "9" * 64
            orphan.pop("assignment_id")
            orphan["assignment_id"] = logical_record_id(orphan, "assignment_id")
            orphan_raw = canonical_json_bytes(orphan)
            orphan_digest = content_digest(orphan_raw)
            self.files[
                f"memory/v1/objects/sha256/{orphan_digest.split(':', 1)[1]}.json"
            ] = orphan_raw
            facet_digests.append(orphan_digest)

        self.files[CATALOGUE] = canonical_json_bytes({
            "format": "sfra.memory.catalogue.v1",
            "schema_version": 1,
            "generation": 4,
            "branch": BRANCH,
            "root": "memory/v1",
            "taxonomy": {
                "taxonomy_id": taxonomy["taxonomy_id"],
                "version": taxonomy["version"],
                "path": taxonomy_path,
                "sha256": taxonomy_digest,
                "status": "active",
            },
            "source_snapshots": [],
            "computation_artifacts": [b1_digest, e2_digest],
            "knowledge_records": [],
            "interaction_records": [],
            "facet_assignments": facet_digests,
            "event_head": {
                "sequence": 4,
                "event_id": "artifact-facet-fixture",
                "event_sha256": "sha256:" + "4" * 64,
            },
            "updated_at": "2026-12-09T12:00:00Z",
        })

    def branch_head(self, branch=BRANCH):
        assert branch == BRANCH
        return HEAD

    def read_file(self, commit_sha, path):
        assert commit_sha == HEAD
        return self.files.get(path)


def test_artifact_query_combines_provenance_node_links_and_descendant_facets():
    reader = MemoryReader(ArtifactFacetPort())
    result = reader.query_artifacts(
        artifact_kind="b1_context_pack",
        source_commit_sha=SOURCE_COMMIT,
        source_repository="yeatu/obsidianGP",
        source_branch="main",
        source_scope="ГП/",
        snapshot_id=SNAPSHOT_B1,
        producer_component="B1",
        producer_version="1.0.0",
        node_id="node-b1-context",
        node_content_hash=NODE_B1_HASH,
        node_role="included",
        interaction_ref=INTERACTION_REF,
        required_facets=[{
            "facet_id": "artifact.domain",
            "value": "artifact.context.detail.index",
        }],
        include_descendants=True,
    )

    assert len(result) == 1
    assert result[0]["record"]["artifact_kind"] == "b1_context_pack"
    assert result[0]["facet_assignments"][0]["state"] == "confirmed"


def test_artifact_facet_query_excludes_proposed_by_default_and_allows_explicit_opt_in():
    reader = MemoryReader(ArtifactFacetPort())
    required = [{"facet_id": "artifact.domain", "value": "artifact.domain.search"}]

    default = reader.query_artifacts(required_facets=required)
    proposed = reader.query_artifacts(required_facets=required, states=("proposed",))

    assert default == []
    assert len(proposed) == 1
    assert proposed[0]["record"]["artifact_kind"] == "e2_search_index"
    assert proposed[0]["facet_assignments"][0]["state"] == "proposed"


def test_artifact_facet_query_supports_any_and_exclusion():
    reader = MemoryReader(ArtifactFacetPort())
    result = reader.query_artifacts(
        required_facets=[
            {"facet_id": "artifact.domain", "value": "artifact.domain.search"},
            {"facet_id": "artifact.domain", "value": "artifact.context.detail.index"},
        ],
        mode="any",
        states=("confirmed", "proposed"),
        exclude=[{"facet_id": "artifact.domain", "value": "artifact.domain.search"}],
        include_descendants=True,
    )

    assert len(result) == 1
    assert result[0]["record"]["artifact_kind"] == "b1_context_pack"


def test_artifact_facet_query_fails_closed_on_orphaned_assignment_target():
    reader = MemoryReader(ArtifactFacetPort(orphan_assignment=True))
    with pytest.raises(MemoryReadError, match="missing artifact"):
        reader.query_artifacts(
            required_facets=[{"facet_id": "artifact.domain"}],
        )


def test_artifact_query_rejects_invalid_node_content_hash():
    reader = MemoryReader(ArtifactFacetPort())
    with pytest.raises(ValueError, match="node_content_hash"):
        reader.query_artifacts(node_content_hash="not-a-digest")


def test_artifact_facet_query_fails_closed_on_payload_hash_mismatch():
    reader = MemoryReader(ArtifactFacetPort(mismatched_artifact_content=True))
    with pytest.raises(MemoryReadError, match="target does not match"):
        reader.query_artifacts(
            required_facets=[{"facet_id": "artifact.domain"}],
        )


def test_artifact_facet_query_applies_half_open_validity_at_as_of():
    reader = MemoryReader(ArtifactFacetPort(
        b1_valid_from="2026-12-10T00:00:00Z",
        b1_valid_until="2026-12-11T00:00:00Z",
    ))
    required = [{
        "facet_id": "artifact.domain.context.detail",
        "value": "artifact.context.detail.index",
    }]

    before_start = reader.query_artifacts(
        required_facets=required,
        states=("confirmed",),
        as_of="2026-12-09T23:59:59Z",
    )
    at_start = reader.query_artifacts(
        required_facets=required,
        states=("confirmed",),
        as_of="2026-12-10T00:00:00Z",
    )
    at_end = reader.query_artifacts(
        required_facets=required,
        states=("confirmed",),
        as_of="2026-12-11T00:00:00Z",
    )

    assert before_start == []
    assert len(at_start) == 1
    assert at_start[0]["record"]["artifact_kind"] == "b1_context_pack"
    assert len(at_start[0]["facet_assignments"]) == 1
    assert at_start[0]["facet_assignments"][0]["valid_from"] == "2026-12-10T00:00:00Z"
    assert at_start[0]["facet_assignments"][0]["valid_until"] == "2026-12-11T00:00:00Z"
    assert at_start[0]["facet_assignments"][0]["valid_from"] == "2026-12-10T00:00:00Z"
    assert at_end == []
