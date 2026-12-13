from __future__ import annotations

import json

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.catalogue_index import INDEX_NODE_PATH_PREFIX, build_catalogue_indexes
from sfra_memory.entity_registry import entity_id_for, relation_id_for
from sfra_memory.reader import MemoryReadError, MemoryReader


BRANCH = "sfra-memory"
COMMIT = "c" * 40
CATALOGUE_PATH = "memory/v1/catalogue/current.json"
TAXONOMY_PATH = "memory/v1/taxonomy/core-v1.json"
FAMILIES = (
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
)


class ExactCommitRegistryPort:
    """Exact-commit synthetic port with no whole-tree enumeration capability."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def branch_head(self, branch: str = BRANCH) -> str:
        assert branch == BRANCH
        return COMMIT

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.calls.append((commit_sha, path))
        if commit_sha != COMMIT:
            raise AssertionError("reader escaped the requested immutable commit")
        return self.files.get(path)

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)


def _entity_record(identity_key: str, label: str, aliases=(), *, supersedes=None):
    identity = {
        "namespace": "sfra",
        "entity_type": "person",
        "identity_key": identity_key,
    }
    entity = {
        "entity_id": entity_id_for(**identity),
        **identity,
        "preferred_label": label,
        "aliases": list(aliases),
    }
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "entity",
        "created_at": "2026-12-11T00:00:00Z",
        "source": None,
        "body": {
            "label": label,
            "content": "Synthetic entity description.",
            "entity": entity,
        },
        "facet_assignments": [],
        "provenance": [{"origin": "synthetic_fixture"}],
    }
    if supersedes is not None:
        record["supersedes"] = supersedes
    record["record_id"] = logical_record_id(record, "record_id")
    return record


def _relation_record(relation_type: str, source_id: str, target_id: str, qualifiers=None):
    qualifiers = qualifiers or {}
    relation = {
        "relation_id": relation_id_for(relation_type, source_id, target_id, qualifiers),
        "relation_type": relation_type,
        "source_entity_id": source_id,
        "target_entity_id": target_id,
        "qualifiers": qualifiers,
    }
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "relation",
        "created_at": "2026-12-11T00:00:00Z",
        "source": None,
        "body": {
            "label": f"Synthetic {relation_type} relation",
            "content": "Synthetic relation description.",
            "relation": relation,
        },
        "facet_assignments": [],
        "provenance": [{"origin": "synthetic_fixture"}],
    }
    record["record_id"] = logical_record_id(record, "record_id")
    return record


def _taxonomy():
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 1,
        "status": "active",
        "created_at": "2026-12-11T00:00:00Z",
        "parent_taxonomy": None,
        "description": "Synthetic genesis taxonomy for candidate V2 Entity Registry fixtures.",
        "review": {
            "reviewer": "owner",
            "reviewed_at": "2026-12-11T00:00:00Z",
            "outcome": "approved",
        },
        "facets": [{
            "facet_id": "entity.kind",
            "parent_id": None,
            "label": "Entity kind",
            "definition": "Classification of an entity.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{"value_id": "person", "label": "Person"}],
            "applies_to": ["entity"],
            "cardinality": "many",
        }, {
            "facet_id": "relation.kind",
            "parent_id": None,
            "label": "Relation kind",
            "definition": "Classification of a relation.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{"value_id": "membership", "label": "Membership"}],
            "applies_to": ["relation"],
            "cardinality": "many",
        }],
    }


def _assignment(entity_id: str, *, target_type: str = "entity", facet_id: str = "entity.kind", value: str = "person"):
    value = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": target_type,
            "target_id": entity_id,
            "content_hash": None,
            "source_commit_sha": None,
        },
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "taxonomy_sha256": None,
        },
        "facet_id": facet_id,
        "value": value,
        "state": "proposed",
        "origin": "model",
        "confidence": 0.91,
        "created_at": "2026-12-11T00:00:01Z",
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "evidence": [{"evidence_type": "rule", "reference": "synthetic"}],
        "review": None,
    }
    value["assignment_id"] = logical_record_id(value, "assignment_id")
    return value


def _registry_port(
    records,
    assignments=(),
    *,
    bad_object_digest=False,
    recompute_assignment_ids=True,
    install_event_ledger=True,
):
    port = ExactCommitRegistryPort()
    taxonomy = _taxonomy()
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)
    port.files[TAXONOMY_PATH] = taxonomy_bytes
    record_digests: list[str] = []
    for record in records:
        raw = canonical_json_bytes(record)
        digest = content_digest(raw)
        record_digests.append(digest)
        path = f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"
        port.files[path] = raw + (b" " if bad_object_digest else b"")

    assignment_digests: list[str] = []
    for assignment in assignments:
        assignment["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
        if recompute_assignment_ids:
            assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
        raw = canonical_json_bytes(assignment)
        digest = content_digest(raw)
        assignment_digests.append(digest)
        port.files[
            f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"
        ] = raw

    catalogue_indexes = {}
    family_values = {
        "knowledge_records": record_digests,
        "interaction_records": [],
        "facet_assignments": assignment_digests,
        "computation_artifacts": [],
    }
    for family in FAMILIES:
        ordered, membership, root_bytes = build_catalogue_indexes(family_values[family])
        root_digest = content_digest(root_bytes)
        root_path = (
            f"memory/v1/catalogue/index-roots/{family}/sha256/"
            f"{root_digest.split(':', 1)[1]}.json"
        )
        port.files[root_path] = root_bytes
        catalogue_indexes[family] = {
            "count": len(family_values[family]),
            "path": root_path,
            "sha256": root_digest,
        }
        for tree in (ordered, membership):
            for node_digest, node_bytes in tree.nodes.items():
                port.files[
                    INDEX_NODE_PATH_PREFIX + node_digest.split(":", 1)[1] + ".json"
                ] = node_bytes

    port.files[CATALOGUE_PATH] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": len(records) + len(assignments),
        "branch": BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": taxonomy["taxonomy_id"],
            "version": taxonomy["version"],
            "path": TAXONOMY_PATH,
            "sha256": taxonomy_sha,
            "status": taxonomy["status"],
        },
        "source_snapshots": [],
        "catalogue_indexes": catalogue_indexes,
        "event_head": None,
        "updated_at": None,
    })
    from _reader_event_ledger_fixture import install_reader_event_ledger

    event_entries = [
        (record, "knowledge_record", "knowledge_record_added", record["record_kind"], record["record_id"])
        for record in records
    ]
    event_entries.extend(
        (
            assignment,
            "facet_assignment",
            "facet_assignment_proposed",
            "facet_assignment",
            assignment["assignment_id"],
        )
        for assignment in assignments
    )
    if install_event_ledger:
        install_reader_event_ledger(port, taxonomy, event_entries)
    return port


def _strip_event_ledger(port: ExactCommitRegistryPort) -> None:
    """Turn a v2 fixture into a genuine pre-lineage catalogue snapshot."""
    for path in tuple(port.files):
        if (
            path.startswith("memory/v1/ledger/v2/")
            or path.startswith("memory/v1/ledger/facet-assignment-lineage/v1/")
            or path == "memory/v1/schemas/facet-taxonomy.schema.json"
        ):
            del port.files[path]
    catalogue = json.loads(port.files[CATALOGUE_PATH])
    catalogue["event_head"] = None
    port.files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)


def test_v2_entity_registry_lists_revisions_resolves_aliases_and_reads_relations_at_exact_commit():
    ada_v1 = _entity_record(
        "fixture/person/ada",
        "Synthetic Ada",
        [{"value": "Shared Alias", "kind": "alternate"}],
    )
    bob = _entity_record(
        "fixture/person/bob",
        "Synthetic Bob",
        [{"value": "Shared Alias", "kind": "alternate"}],
    )
    ada_v2 = _entity_record(
        "fixture/person/ada",
        "Synthetic Ada Lovelace",
        [
            {"value": "Synthetic Ada", "kind": "former"},
            {"value": "Shared Alias", "kind": "alternate"},
        ],
        supersedes=ada_v1["record_id"],
    )
    ada_id = ada_v1["body"]["entity"]["entity_id"]
    bob_id = bob["body"]["entity"]["entity_id"]
    forward = _relation_record("member_of", ada_id, bob_id, {"role": "synthetic"})
    reverse = _relation_record("member_of", bob_id, ada_id, {"role": "synthetic"})
    port = _registry_port([ada_v1, bob, ada_v2, forward, reverse])
    reader = MemoryReader(port)

    registry = reader.list_entity_registry(commit_sha=COMMIT)
    assert registry["memory_commit_sha"] == COMMIT
    assert registry["entity_count"] == 2
    assert registry["relation_count"] == 2
    ada = next(item for item in registry["entities"] if item["entity_id"] == ada_id)
    assert ada["record_id"] == ada_v2["record_id"]
    assert ada["entity"]["preferred_label"] == "Synthetic Ada Lovelace"

    exact = reader.resolve_entity(ada_id, commit_sha=COMMIT)
    assert exact["status"] == "resolved"
    assert exact["candidates"][0]["entity_id"] == ada_id

    ambiguous = reader.resolve_entity("Shared Alias", commit_sha=COMMIT)
    assert ambiguous["status"] == "ambiguous"
    assert ambiguous["match_count"] == 2
    assert {item["entity_id"] for item in ambiguous["candidates"]} == {ada_id, bob_id}

    outgoing = reader.list_entity_relations(ada_id, direction="outgoing", commit_sha=COMMIT)
    incoming = reader.list_entity_relations(ada_id, direction="incoming", commit_sha=COMMIT)
    assert outgoing["match_count"] == 1
    assert incoming["match_count"] == 1
    assert outgoing["relations"][0]["target"]["entity_id"] == bob_id
    assert incoming["relations"][0]["source"]["entity_id"] == bob_id

    assert not hasattr(port, "list_paths")
    assert all(commit_sha == COMMIT for commit_sha, _path in port.calls)
    assert any("/objects/sha256/" in path for _commit, path in port.calls)


def test_v2_entity_registry_hydrates_entity_facet_assignments_from_paged_catalogue():
    entity = _entity_record("fixture/person/with-facet", "Synthetic Person")
    entity_id = entity["body"]["entity"]["entity_id"]
    assignment = _assignment(entity_id)
    port = _registry_port([entity], [assignment])

    result = MemoryReader(port).list_entity_registry(commit_sha=COMMIT)
    assert result["entity_count"] == 1
    assert result["entities"][0]["entity_id"] == entity_id
    assert result["entities"][0]["facet_assignments"] == [assignment]


def test_v2_entity_registry_hydrates_relation_facet_assignments_in_relation_results():
    alice = _entity_record("fixture/person/relation-alice", "Synthetic Alice")
    bob = _entity_record("fixture/person/relation-bob", "Synthetic Bob")
    relation = _relation_record(
        "member_of",
        alice["body"]["entity"]["entity_id"],
        bob["body"]["entity"]["entity_id"],
    )
    relation_id = relation["body"]["relation"]["relation_id"]
    assignment = _assignment(
        relation_id,
        target_type="relation",
        facet_id="relation.kind",
        value="membership",
    )
    port = _registry_port([alice, bob, relation], [assignment])

    result = MemoryReader(port).list_entity_relations(
        alice["body"]["entity"]["entity_id"],
        direction="outgoing",
        commit_sha=COMMIT,
    )

    assert result["match_count"] == 1
    assert result["relations"][0]["relation_id"] == relation_id
    assert result["relations"][0]["facet_assignments"] == [assignment]


def test_v2_entity_registry_fails_closed_on_missing_relation_endpoint():
    entity = _entity_record("fixture/person/existing", "Synthetic Person")
    missing_id = entity_id_for("sfra", "organization", "fixture/organization/missing")
    relation = _relation_record(
        "member_of",
        entity["body"]["entity"]["entity_id"],
        missing_id,
    )
    port = _registry_port([entity, relation])

    with pytest.raises(MemoryReadError, match="v2 entity registry failed"):
        MemoryReader(port).list_entity_registry(commit_sha=COMMIT)


def test_v2_entity_registry_rejects_revision_predecessor_after_successor():
    root = _entity_record("fixture/person/reverse-order", "Synthetic Root")
    child = _entity_record(
        "fixture/person/reverse-order",
        "Synthetic Child",
        supersedes=root["record_id"],
    )
    port = _registry_port([child, root])

    with pytest.raises(
        MemoryReadError,
        match="revision predecessor must appear earlier in the catalogue",
    ):
        MemoryReader(port).list_entity_registry(commit_sha=COMMIT)


def test_v2_entity_registry_rejects_reverse_ordered_revision_across_catalogue_pages():
    root = _entity_record("fixture/person/reverse-order-pages", "Synthetic Root")
    child = _entity_record(
        "fixture/person/reverse-order-pages",
        "Synthetic Child",
        supersedes=root["record_id"],
    )
    unrelated = [
        _entity_record(
            f"fixture/person/revision-page-{number:03d}",
            f"Synthetic Person {number:03d}",
        )
        for number in range(127)
    ]
    # The successor appears on page one; its predecessor is on page two.
    port = _registry_port([child, *unrelated, root])

    with pytest.raises(
        MemoryReadError,
        match="revision predecessor must appear earlier in the catalogue",
    ):
        MemoryReader(port).list_entity_registry(commit_sha=COMMIT)

    assert all(commit_sha == COMMIT for commit_sha, _path in port.calls)
    assert any(path.startswith(INDEX_NODE_PATH_PREFIX) for _commit, path in port.calls)


@pytest.mark.parametrize("record_kind", ["entity", "relation"])
def test_v2_entity_registry_rejects_unsupported_knowledge_schema_version(record_kind):
    if record_kind == "entity":
        record = _entity_record("fixture/person/schema-version", "Synthetic Person")
        records = [record]
    else:
        left = _entity_record("fixture/person/schema-left", "Synthetic Left")
        right = _entity_record("fixture/person/schema-right", "Synthetic Right")
        record = _relation_record(
            "member_of",
            left["body"]["entity"]["entity_id"],
            right["body"]["entity"]["entity_id"],
        )
        records = [left, right, record]

    record["schema_version"] = 2
    record["record_id"] = logical_record_id(record, "record_id")
    port = _registry_port(records)

    with pytest.raises(
        MemoryReadError,
        match="unsupported schema version",
    ):
        MemoryReader(port).list_entity_registry(commit_sha=COMMIT)


def test_v2_entity_registry_fails_closed_on_noncanonical_content_addressed_objects():
    entity = _entity_record("fixture/person/canonical", "Synthetic Person")
    port = _registry_port([entity], bad_object_digest=True)

    with pytest.raises(MemoryReadError, match="missing, oversized or corrupt"):
        MemoryReader(port).list_entity_registry(commit_sha=COMMIT)

def test_v2_entity_registry_rejects_assignment_with_wrong_logical_identity():
    entity = _entity_record("fixture/person/bad-assignment", "Synthetic Person")
    assignment = _assignment(entity["body"]["entity"]["entity_id"])
    assignment["assignment_id"] = "sha256:" + "f" * 64
    port = _registry_port(
        [entity],
        [assignment],
        recompute_assignment_ids=False,
        install_event_ledger=False,
    )

    with pytest.raises(MemoryReadError, match="canonical form or logical identity"):
        MemoryReader(port).list_entity_registry(commit_sha=COMMIT)


def test_v2_entity_registry_paginates_knowledge_catalogue_beyond_one_page():
    records = [
        _entity_record(
            f"fixture/person/page-{number:03d}",
            f"Synthetic Person {number:03d}",
        )
        for number in range(130)
    ]
    port = _registry_port(records)
    result = MemoryReader(port).list_entity_registry(commit_sha=COMMIT)

    assert result["memory_commit_sha"] == COMMIT
    assert result["entity_count"] == 130
    assert result["relation_count"] == 0
    assert len(result["entities"]) == 130
    index_node_reads = [
        path for commit_sha, path in port.calls
        if commit_sha == COMMIT and path.startswith(INDEX_NODE_PATH_PREFIX)
    ]
    assert len(index_node_reads) >= 2
    assert all(commit_sha == COMMIT for commit_sha, _path in port.calls)
    assert not hasattr(port, "list_paths")


def test_v2_entity_registry_paginates_facet_assignment_catalogue_beyond_one_page():
    entity = _entity_record("fixture/person/facet-pages", "Synthetic Person")
    entity_id = entity["body"]["entity"]["entity_id"]
    assignments = []
    for number in range(130):
        assignment = _assignment(entity_id)
        assignment["evidence"][0]["reference"] = f"synthetic-rule-{number:03d}"
        assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
        assignments.append(assignment)

    port = _registry_port([entity], assignments)
    result = MemoryReader(port).list_entity_registry(commit_sha=COMMIT)

    assert result["entity_count"] == 1
    hydrated = result["entities"][0]["facet_assignments"]
    assert len(hydrated) == 130
    assert [item["assignment_id"] for item in hydrated] == [
        item["assignment_id"] for item in assignments
    ]
    assignment_node_reads = [
        path for commit_sha, path in port.calls
        if commit_sha == COMMIT and path.startswith(INDEX_NODE_PATH_PREFIX)
    ]
    assert len(assignment_node_reads) >= 3
    assert all(commit_sha == COMMIT for commit_sha, _path in port.calls)
    assert not hasattr(port, "list_paths")


def test_v2_entity_registry_returns_relation_facet_assignments_on_relation_edges():
    ada = _entity_record("fixture/person/relation-facets-ada", "Synthetic Ada")
    bob = _entity_record("fixture/person/relation-facets-bob", "Synthetic Bob")
    ada_id = ada["body"]["entity"]["entity_id"]
    bob_id = bob["body"]["entity"]["entity_id"]
    relation = _relation_record("member_of", ada_id, bob_id)
    relation_id = relation["body"]["relation"]["relation_id"]
    assignment = _assignment(
        relation_id,
        target_type="relation",
        facet_id="relation.kind",
        value="membership",
    )
    port = _registry_port([ada, bob, relation], [assignment])

    result = MemoryReader(port).list_entity_relations(
        ada_id,
        direction="outgoing",
        commit_sha=COMMIT,
    )

    assert result["match_count"] == 1
    edge = result["relations"][0]
    assert edge["relation_id"] == relation_id
    assert edge["facet_assignments"] == [assignment]

def test_v2_entity_registry_rejects_unsupported_facet_assignment_schema_version():
    entity = _entity_record("fixture/person/assignment-schema", "Synthetic Person")
    assignment = _assignment(entity["body"]["entity"]["entity_id"])
    assignment["schema_version"] = 2
    assignment.pop("assignment_id")
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    port = _registry_port([entity], [assignment])

    with pytest.raises(MemoryReadError, match="assignment schema"):
        MemoryReader(port).list_entity_registry(commit_sha=COMMIT)


def test_v2_entity_registry_rejects_non_string_assignment_target_id():
    entity = _entity_record("fixture/person/assignment-target-type", "Synthetic Person")
    assignment = _assignment([entity["body"]["entity"]["entity_id"]])
    assignment.pop("assignment_id")
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    port = _registry_port([entity], [assignment])

    with pytest.raises(MemoryReadError, match="target identity is malformed"):
        MemoryReader(port).list_entity_registry(commit_sha=COMMIT)



def test_v2_entity_registry_rejects_non_string_assignment_target_type():
    entity = _entity_record("fixture/person/assignment-target-field", "Synthetic Person")
    assignment = _assignment(entity["body"]["entity"]["entity_id"])
    assignment["target"]["target_type"] = ["entity"]
    assignment.pop("assignment_id")
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    port = _registry_port([entity], [assignment])

    with pytest.raises(MemoryReadError, match="target identity is malformed"):
        MemoryReader(port).list_entity_registry(commit_sha=COMMIT)


@pytest.mark.parametrize("target_type", ["entity", "relation"])
def test_v2_entity_registry_accepts_exact_hash_of_prior_typed_revision(
    target_type: str,
) -> None:
    if target_type == "entity":
        original = _entity_record("fixture/content-hash/entity", "Synthetic Entity v1")
        latest = _entity_record(
            "fixture/content-hash/entity",
            "Synthetic Entity v2",
            supersedes=original["record_id"],
        )
        stable_id = original["body"]["entity"]["entity_id"]
        records = [original, latest]
        assignment = _assignment(stable_id)
        projection_key = "entities"
    else:
        left = _entity_record("fixture/content-hash/relation-left", "Synthetic Left")
        right = _entity_record("fixture/content-hash/relation-right", "Synthetic Right")
        original = _relation_record(
            "member_of",
            left["body"]["entity"]["entity_id"],
            right["body"]["entity"]["entity_id"],
        )
        latest = dict(original)
        latest["body"] = dict(original["body"])
        latest["body"]["label"] = "Synthetic revised relation"
        latest["supersedes"] = original["record_id"]
        latest["record_id"] = logical_record_id(latest, "record_id")
        stable_id = original["body"]["relation"]["relation_id"]
        records = [left, right, original, latest]
        assignment = _assignment(
            stable_id,
            target_type="relation",
            facet_id="relation.kind",
            value="membership",
        )
        projection_key = "relations"

    assignment["target"]["content_hash"] = content_digest(canonical_json_bytes(original))
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    reader = MemoryReader(_registry_port(records, [assignment]))
    snapshot = reader._entity_registry_snapshot(COMMIT)

    original_item = snapshot["item_by_record_id"][original["record_id"]]
    latest_item = snapshot["item_by_record_id"][latest["record_id"]]
    assert original_item["facet_assignments"] == [assignment]
    assert latest_item["facet_assignments"] == []
    assert snapshot["registry"][projection_key][stable_id]["record_id"] == latest["record_id"]


@pytest.mark.parametrize("target_type", ["entity", "relation"])
def test_v2_entity_registry_rejects_mismatched_typed_revision_content_hash(
    target_type: str,
) -> None:
    if target_type == "entity":
        entity = _entity_record("fixture/content-hash/mismatch-entity", "Synthetic Entity")
        unrelated = _entity_record(
            "fixture/content-hash/mismatch-unrelated-entity",
            "Synthetic Unrelated Entity",
        )
        stable_id = entity["body"]["entity"]["entity_id"]
        records = [entity, unrelated]
        wrong_revision_hash = content_digest(canonical_json_bytes(unrelated))
        assignment = _assignment(stable_id)
    else:
        left = _entity_record("fixture/content-hash/mismatch-relation-left", "Synthetic Left")
        right = _entity_record("fixture/content-hash/mismatch-relation-right", "Synthetic Right")
        other_left = _entity_record(
            "fixture/content-hash/mismatch-relation-other-left",
            "Synthetic Other Left",
        )
        other_right = _entity_record(
            "fixture/content-hash/mismatch-relation-other-right",
            "Synthetic Other Right",
        )
        relation = _relation_record(
            "member_of",
            left["body"]["entity"]["entity_id"],
            right["body"]["entity"]["entity_id"],
        )
        unrelated_relation = _relation_record(
            "member_of",
            other_left["body"]["entity"]["entity_id"],
            other_right["body"]["entity"]["entity_id"],
        )
        stable_id = relation["body"]["relation"]["relation_id"]
        records = [left, right, other_left, other_right, relation, unrelated_relation]
        wrong_revision_hash = content_digest(canonical_json_bytes(unrelated_relation))
        assignment = _assignment(
            stable_id,
            target_type="relation",
            facet_id="relation.kind",
            value="membership",
        )
    assignment["target"]["content_hash"] = wrong_revision_hash
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    reader = MemoryReader(_registry_port(records, [assignment]))

    with pytest.raises(
        MemoryReadError,
        match=rf"v2 {target_type} facet assignment content hash does not match an exact Registry revision",
    ):
        reader.list_entity_registry(commit_sha=COMMIT)


@pytest.mark.parametrize("target_type", ["entity", "relation"])
def test_v2_query_knowledge_records_keeps_legacy_typed_assignment_on_latest_revision(
    target_type: str,
) -> None:
    if target_type == "entity":
        original = _entity_record(
            "fixture/content-hash/legacy-query-entity",
            "Synthetic Entity v1",
        )
        latest = _entity_record(
            "fixture/content-hash/legacy-query-entity",
            "Synthetic Entity v2",
            supersedes=original["record_id"],
        )
        target_id = original["body"]["entity"]["entity_id"]
        records = [original, latest]
        assignment = _assignment(target_id)
    else:
        left = _entity_record(
            "fixture/content-hash/legacy-query-relation-left",
            "Synthetic Relation Left",
        )
        right = _entity_record(
            "fixture/content-hash/legacy-query-relation-right",
            "Synthetic Relation Right",
        )
        original = _relation_record(
            "member_of",
            left["body"]["entity"]["entity_id"],
            right["body"]["entity"]["entity_id"],
        )
        latest = _relation_record(
            "member_of",
            left["body"]["entity"]["entity_id"],
            right["body"]["entity"]["entity_id"],
        )
        latest["body"]["label"] = "Synthetic revised membership relation"
        latest["body"]["content"] = "Synthetic revised relation description."
        latest["supersedes"] = original["record_id"]
        latest["record_id"] = logical_record_id(latest, "record_id")
        target_id = original["body"]["relation"]["relation_id"]
        records = [left, right, original, latest]
        assignment = _assignment(
            target_id,
            target_type="relation",
            facet_id="relation.kind",
            value="membership",
        )

    port = _registry_port(records, [assignment])
    _strip_event_ledger(port)
    reader = MemoryReader(port)
    catalogue = json.loads(port.files[CATALOGUE_PATH])
    selected = reader._list_knowledge_records_from_snapshot(
        COMMIT,
        catalogue,
    )

    by_record_id = {item["record"]["record_id"]: item for item in selected}
    assert by_record_id[original["record_id"]]["facet_assignments"] == []
    assert by_record_id[latest["record_id"]]["facet_assignments"] == [assignment]

    # Exercise the public query path against the same genuinely pre-lineage
    # V2 snapshot. Legacy assignments remain queryable, but only on the
    # matching latest typed Registry revision.
    facet_filter = (
        {"facet_id": "entity.kind", "value": "person"}
        if target_type == "entity"
        else {"facet_id": "relation.kind", "value": "membership"}
    )
    result = reader.query_knowledge_records(
        [facet_filter],
        states=("proposed",),
        limit=10,
        commit_sha=COMMIT,
    )
    assert result["total_matches"] == 1
    assert len(result["results"]) == 1
    assert result["results"][0]["record"]["record_id"] == latest["record_id"]
    assert result["results"][0]["facet_assignments"] == [assignment]

def test_legacy_v2_reader_rejects_unindexed_assignment_successor_transition() -> None:
    entity = _entity_record(
        "fixture/legacy-v2/unindexed-successor",
        "Synthetic legacy-v2 assignment target",
    )
    target_id = entity["body"]["entity"]["entity_id"]
    predecessor = _assignment(target_id)
    successor = _assignment(target_id)
    successor["created_at"] = "2026-12-11T00:00:02Z"
    successor["supersedes"] = predecessor["assignment_id"]
    successor["assignment_id"] = logical_record_id(successor, "assignment_id")

    port = _registry_port(
        [entity],
        [predecessor, successor],
        install_event_ledger=False,
    )
    _strip_event_ledger(port)
    with pytest.raises(
        MemoryReadError,
        match="legacy candidate-v2 assignment transitions require exact EventLedger and lineage anchors",
    ):
        MemoryReader(port).query_knowledge_records(
            [{"facet_id": "entity.kind", "value": "person"}],
            states=("proposed",),
            limit=10,
            commit_sha=COMMIT,
        )

def test_legacy_v2_reader_rejects_unindexed_superseded_state() -> None:
    entity = _entity_record(
        "fixture/legacy-v2/unindexed-superseded-state",
        "Synthetic legacy-v2 superseded target",
    )
    target_id = entity["body"]["entity"]["entity_id"]
    predecessor = _assignment(target_id)
    superseded = _assignment(target_id)
    superseded.update({
        "state": "superseded",
        "origin": "reviewer",
        "created_at": "2026-12-11T00:00:02Z",
        "supersedes": predecessor["assignment_id"],
        "review": {
            "reviewer": "synthetic-owner",
            "reviewed_at": "2026-12-11T00:00:02Z",
            "outcome": "rejected",
        },
    })
    superseded["assignment_id"] = logical_record_id(superseded, "assignment_id")

    port = _registry_port(
        [entity],
        [predecessor, superseded],
        install_event_ledger=False,
    )
    _strip_event_ledger(port)
    with pytest.raises(
        MemoryReadError,
        match="legacy candidate-v2 assignment transitions require exact EventLedger and lineage anchors",
    ):
        MemoryReader(port).query_knowledge_records(
            [{"facet_id": "entity.kind", "value": "person"}],
            states=("proposed",),
            limit=10,
            commit_sha=COMMIT,
        )

def test_legacy_v2_reader_rejects_missing_event_ledger_head_when_catalogue_declares_it() -> None:
    entity = _entity_record(
        "fixture/legacy-v2/missing-event-ledger-head",
        "Synthetic ledger-backed catalogue",
    )
    target_id = entity["body"]["entity"]["entity_id"]
    assignment = _assignment(target_id)
    port = _registry_port([entity], [assignment])

    # Remove both authenticated sidecar entry points but retain the catalogue
    # declaration. This is a damaged ledger-backed snapshot, not a legacy V2
    # snapshot that genuinely predates EventLedger.
    del port.files["memory/v1/ledger/v2/HEAD.json"]
    del port.files["memory/v1/ledger/facet-assignment-lineage/v1/HEAD.json"]

    with pytest.raises(
        MemoryReadError,
        match="catalogue declares an EventLedger HEAD but the exact HEAD file is missing",
    ):
        MemoryReader(port).query_knowledge_records(
            [{"facet_id": "entity.kind", "value": "person"}],
            states=("proposed",),
            limit=10,
            commit_sha=COMMIT,
        )

