from __future__ import annotations

import pytest

import sfra_memory.entity_registry_stream as stream_audit
from sfra_memory.entity_registry import EntityRegistryValidationError
from sfra_memory.entity_registry_stream import (
    EntityRegistryStreamAudit,
    EntityRegistryStreamAuditError,
)


class _NoIterationList(list):
    def __iter__(self):
        raise AssertionError("membership lookup must not scan revision history")


def test_entity_and_relation_membership_probes_use_indexes(monkeypatch):
    monkeypatch.setattr(
        stream_audit,
        "validate_entity_record",
        lambda record: {"entity_id": "ent:synthetic"},
    )
    monkeypatch.setattr(
        stream_audit,
        "validate_relation_record",
        lambda record: {
            "relation_id": "rel:synthetic",
            "source_entity_id": "ent:synthetic",
            "target_entity_id": "ent:synthetic",
        },
    )
    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record({"record_kind": "entity", "record_id": "entity-record"})
    audit.add_knowledge_record({"record_kind": "relation", "record_id": "relation-record"})

    # If contains_* regresses to scanning the retained revision descriptors,
    # these list implementations make the test fail deterministically.
    audit._entities = _NoIterationList(audit._entities)
    audit._relations = _NoIterationList(audit._relations)

    assert audit.contains_entity("ent:synthetic")
    assert not audit.contains_entity("ent:missing")
    assert audit.contains_relation("rel:synthetic")
    assert not audit.contains_relation("rel:missing")


@pytest.mark.parametrize(
    ("record_kind", "validator_name", "stable_key", "record_id"),
    [
        ("entity", "validate_entity_record", "entity_id", "ent:invalid"),
        ("relation", "validate_relation_record", "relation_id", "rel:invalid"),
    ],
)
def test_invalid_registry_record_is_not_added_to_membership_index(
    monkeypatch,
    record_kind,
    validator_name,
    stable_key,
    record_id,
):
    def reject(_record):
        raise EntityRegistryValidationError("synthetic invalid record")

    monkeypatch.setattr(stream_audit, validator_name, reject)
    audit = EntityRegistryStreamAudit()

    with pytest.raises(EntityRegistryStreamAuditError, match="identity record is invalid"):
        audit.add_knowledge_record({"record_kind": record_kind, "record_id": "bad-record"})

    assert audit.entity_revision_count == 0
    assert audit.relation_revision_count == 0
    assert not audit.contains_entity("ent:invalid")
    assert not audit.contains_relation("rel:invalid")
