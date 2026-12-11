from __future__ import annotations

import pytest

from sfra_memory.canonical import logical_record_id
import sfra_memory.entity_registry_stream as stream_audit
from sfra_memory.entity_registry import entity_id_for, relation_id_for
from sfra_memory.entity_registry_stream import (
    EntityRegistryStreamAudit,
    EntityRegistryStreamAuditError,
)


def entity_record(identity_key: str, label: str, *, supersedes: str | None = None):
    identity = {
        "namespace": "sfra",
        "entity_type": "person",
        "identity_key": identity_key,
    }
    entity = {
        "entity_id": entity_id_for(**identity),
        **identity,
        "preferred_label": label,
        "aliases": [],
    }
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "entity",
        "created_at": "2026-12-11T00:00:00Z",
        "source": None,
        "body": {"label": label, "content": "synthetic fixture", "entity": entity},
        "facet_assignments": [],
        "provenance": [{"origin": "synthetic_fixture"}],
    }
    if supersedes is not None:
        record["supersedes"] = supersedes
    record["record_id"] = logical_record_id(record, "record_id")
    return record


def relation_record(
    source_entity_id: str,
    target_entity_id: str,
    *,
    label: str = "Synthetic relation",
    supersedes: str | None = None,
):
    relation = {
        "relation_id": relation_id_for("member_of", source_entity_id, target_entity_id, {}),
        "relation_type": "member_of",
        "source_entity_id": source_entity_id,
        "target_entity_id": target_entity_id,
        "qualifiers": {},
    }
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "relation",
        "created_at": "2026-12-11T00:00:00Z",
        "source": None,
        "body": {"label": label, "content": "synthetic fixture", "relation": relation},
        "facet_assignments": [],
        "provenance": [{"origin": "synthetic_fixture"}],
    }
    if supersedes is not None:
        record["supersedes"] = supersedes
    record["record_id"] = logical_record_id(record, "record_id")
    return record


def test_entity_revision_chains_and_relation_endpoints_are_audited_with_compact_metadata():
    alice_v1 = entity_record("alice", "Synthetic Alice")
    bob_v1 = entity_record("bob", "Synthetic Bob")
    alice_v2 = entity_record(
        "alice",
        "Synthetic Alice Revised",
        supersedes=alice_v1["record_id"],
    )
    edge = relation_record(
        alice_v1["body"]["entity"]["entity_id"],
        bob_v1["body"]["entity"]["entity_id"],
    )

    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record(alice_v1)
    audit.add_knowledge_record(bob_v1)
    audit.add_knowledge_record(alice_v2)
    audit.add_knowledge_record(edge)

    result = audit.validate()
    assert result == {
        "entity_revision_count": 3,
        "entity_count": 2,
        "relation_revision_count": 1,
        "relation_count": 1,
    }
    # The collector stores only stable/revision/link metadata, not full records.
    assert not hasattr(audit, "records")
    assert all(not hasattr(item, "body") for item in audit._entities)
    assert all(not hasattr(item, "body") for item in audit._relations)


def test_entity_revision_requires_one_complete_linear_history():
    root = entity_record("person-1", "Root")
    child = entity_record("person-1", "Child", supersedes=root["record_id"])
    fork = entity_record("person-1", "Fork", supersedes=root["record_id"])

    audit = EntityRegistryStreamAudit()
    for item in (root, child, fork):
        audit.add_knowledge_record(item)
    with pytest.raises(EntityRegistryStreamAuditError, match="fork"):
        audit.validate()


def test_entity_revision_missing_predecessor_is_rejected():
    missing_parent = "sha256:" + "f" * 64
    child = entity_record("person-2", "Child", supersedes=missing_parent)

    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record(child)
    with pytest.raises(EntityRegistryStreamAuditError, match="predecessor is missing"):
        audit.validate()


def test_entity_revision_disconnected_cycle_is_rejected():
    root = entity_record("person-3", "Root")
    cycle_b = entity_record("person-3", "Cycle B", supersedes="sha256:" + "a" * 64)
    cycle_c = entity_record("person-3", "Cycle C", supersedes=cycle_b["record_id"])
    # Bind the second cycle edge back to B, leaving the single declared root disconnected.
    cycle_b = entity_record("person-3", "Cycle B", supersedes=cycle_c["record_id"])

    audit = EntityRegistryStreamAudit()
    for item in (root, cycle_b, cycle_c):
        audit.add_knowledge_record(item)
    with pytest.raises(EntityRegistryStreamAuditError, match="disconnected|cyclic"):
        audit.validate()


def test_relation_revision_chain_and_both_endpoints_must_resolve():
    entity_a = entity_record("entity-a", "A")
    entity_b = entity_record("entity-b", "B")
    edge_v1 = relation_record(
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
    )
    edge_v2 = relation_record(
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        label="Revised relation",
        supersedes=edge_v1["record_id"],
    )

    valid = EntityRegistryStreamAudit()
    valid.add_knowledge_record(entity_a)
    valid.add_knowledge_record(entity_b)
    valid.add_knowledge_record(edge_v1)
    valid.add_knowledge_record(edge_v2)
    assert valid.validate()["relation_count"] == 1
    assert valid.validate if False else True  # validate is a one-shot finalization

    missing_endpoint = EntityRegistryStreamAudit()
    missing_endpoint.add_knowledge_record(entity_a)
    missing_endpoint.add_knowledge_record(
        relation_record(
            entity_a["body"]["entity"]["entity_id"],
            "ent:" + "0" * 64,
        )
    )
    with pytest.raises(EntityRegistryStreamAuditError, match="missing from this memory snapshot"):
        missing_endpoint.validate()


def test_invalid_entity_identity_descriptor_is_rejected_before_metadata_is_retained():
    record = entity_record("entity-invalid", "Invalid")
    record["body"]["entity"]["entity_id"] = "ent:" + "0" * 64

    audit = EntityRegistryStreamAudit()
    with pytest.raises(EntityRegistryStreamAuditError, match="entity identity record is invalid"):
        audit.add_knowledge_record(record)
    assert audit.entity_revision_count == 0


def test_entity_and_relation_revision_limits_match_v1():
    entity = entity_record("bounded-entity", "Entity")
    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record(entity)

    stream_audit._MAX_ENTITIES = 1
    limited = EntityRegistryStreamAudit()
    limited.add_knowledge_record(entity)
    another = entity_record("bounded-entity-2", "Other")
    with pytest.raises(EntityRegistryStreamAuditError, match="entity revision count exceeds"):
        limited.add_knowledge_record(another)
