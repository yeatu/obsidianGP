from __future__ import annotations

import json

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
import sfra_memory.entity_registry_stream as stream_audit
from sfra_memory.entity_registry import entity_id_for, relation_id_for
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EventLedgerIndexPair,
    EventLedgerStreamAuditError,
    _validate_facet_assignment_registry_target,
    audit_event_ledger_stream,
    build_event_ledger_indexes,
    event_ledger_root_path,
    prepare_event_ledger_commit,
)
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


def test_entity_revision_requires_exactly_one_root():
    root_a = entity_record("person-3", "Root A")
    root_b = entity_record("person-3", "Root B")

    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record(root_a)
    audit.add_knowledge_record(root_b)
    with pytest.raises(EntityRegistryStreamAuditError, match="exactly one root"):
        audit.validate()


def test_entity_revision_cannot_reference_a_later_event_as_its_predecessor():
    root = entity_record("forward-entity", "Root")
    child = entity_record(
        "forward-entity",
        "Child",
        supersedes=root["record_id"],
    )

    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record(child)
    audit.add_knowledge_record(root)
    with pytest.raises(EntityRegistryStreamAuditError, match="must appear earlier"):
        audit.validate()


def test_relation_revision_cannot_reference_a_later_event_as_its_predecessor():
    entity_a = entity_record("forward-relation-a", "A")
    entity_b = entity_record("forward-relation-b", "B")
    root = relation_record(
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        label="Root relation",
    )
    child = relation_record(
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        label="Revised relation",
        supersedes=root["record_id"],
    )

    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record(entity_a)
    audit.add_knowledge_record(entity_b)
    audit.add_knowledge_record(child)
    audit.add_knowledge_record(root)
    with pytest.raises(EntityRegistryStreamAuditError, match="must appear earlier"):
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


def test_each_relation_revision_requires_preexisting_entity_endpoints():
    entity_a = entity_record("ordered-endpoint-a", "A")
    entity_b = entity_record("ordered-endpoint-b", "B")
    edge_v1 = relation_record(
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        label="Relation before second endpoint",
    )
    edge_v2 = relation_record(
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        label="Later relation revision",
        supersedes=edge_v1["record_id"],
    )

    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record(entity_a)
    audit.add_knowledge_record(edge_v1)
    audit.add_knowledge_record(entity_b)
    audit.add_knowledge_record(edge_v2)

    # The final snapshot has both endpoint entities and a valid relation
    # revision chain, but the first relation event predates one endpoint.
    with pytest.raises(EntityRegistryStreamAuditError, match="relation endpoint must appear earlier"):
        audit.validate()


def test_invalid_entity_identity_descriptor_is_rejected_before_metadata_is_retained():
    record = entity_record("entity-invalid", "Invalid")
    record["body"]["entity"]["entity_id"] = "ent:" + "0" * 64

    audit = EntityRegistryStreamAudit()
    with pytest.raises(EntityRegistryStreamAuditError, match="entity identity record is invalid"):
        audit.add_knowledge_record(record)
    assert audit.entity_revision_count == 0


def test_entity_and_relation_revision_limits_match_v1(monkeypatch):
    entity = entity_record("bounded-entity", "Entity")
    monkeypatch.setattr(stream_audit, "_MAX_ENTITIES", 1)
    limited = EntityRegistryStreamAudit()
    limited.add_knowledge_record(entity)
    another = entity_record("bounded-entity-2", "Other")
    with pytest.raises(EntityRegistryStreamAuditError, match="entity revision count exceeds"):
        limited.add_knowledge_record(another)


class _EntityAuditPort:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.head = "a" * 40
        self.snapshots = {self.head: dict(files)}
        self.counter = 0

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        return self.snapshots.get(commit_sha, {}).get(path)

    def commit_files(self, updates: dict[str, bytes]) -> str:
        next_files = dict(self.snapshots[self.head])
        next_files.update(updates)
        self.counter += 1
        self.head = f"{self.counter:040x}"
        self.snapshots[self.head] = next_files
        return self.head


def _entity_audit_port() -> _EntityAuditPort:
    pair, root_bytes = build_event_ledger_indexes([])
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    files = pair.pending_updates()
    files[root_path] = root_bytes
    files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "format": "sfra.memory.event-ledger-head.v2",
        "schema_version": 2,
        "sequence": 0,
        "event_count": 0,
        "event_id_key": None,
        "event_sha256": None,
        "previous_event_sha256": None,
        "root_path": root_path,
        "root_sha256": root_sha,
    })
    files["memory/v1/schemas/knowledge-record.schema.json"] = canonical_json_bytes({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["format", "schema_version", "record_id"],
        "properties": {
            "format": {"const": "sfra.knowledge-record.v1"},
            "schema_version": {"const": 1},
            "record_id": {"type": "string", "minLength": 1},
        },
        "additionalProperties": True,
    })
    return _EntityAuditPort(files)


def _append_entity_audit_record(
    port: _EntityAuditPort,
    record: dict,
    number: int,
    *,
    target_type: str | None = None,
) -> None:
    head_bytes = port.read_file(port.head, EVENT_LEDGER_HEAD_PATH)
    assert head_bytes is not None
    head = json.loads(head_bytes)
    root_bytes = port.read_file(port.head, head["root_path"])
    assert root_bytes is not None
    pair = EventLedgerIndexPair.from_root_descriptor(port, port.head, root_bytes)
    payload = canonical_json_bytes(record)
    event_id = f"entity-audit-{number}"
    event = canonical_json_bytes({
        "format": "sfra.memory.event.v1",
        "schema_version": 1,
        "event_id": event_id,
        "sequence": pair.event_count + 1,
        "event_type": "knowledge_record_added",
        "created_at": "2026-12-11T00:00:00Z",
        "actor": {"actor_type": "system", "actor_id": "synthetic-audit-test"},
        "target": {
            "target_type": target_type or record["record_kind"],
            "target_id": record["record_id"],
        },
        "payload_sha256": content_digest(payload),
        "previous_event_sha256": (
            pair.ordered.get(pair.event_count - 1) if pair.event_count else None
        ),
        "metadata": {"record_kind": "knowledge_record"},
    })
    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event,
        payload_object_bytes=payload,
    )
    assert plan is not None
    port.commit_files(plan.updates)


def test_candidate_stream_audit_replays_entity_revisions_and_relation_endpoints():
    entity_a = entity_record("stream-alice", "Stream Alice")
    entity_b = entity_record("stream-group", "Stream Group")
    entity_a_v2 = entity_record(
        "stream-alice",
        "Stream Alice Revised",
        supersedes=entity_a["record_id"],
    )
    relation = relation_record(
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
    )
    port = _entity_audit_port()
    for number, record in enumerate((entity_a, entity_b, entity_a_v2, relation), start=1):
        _append_entity_audit_record(port, record, number)

    result = audit_event_ledger_stream(port, port.head, page_size=1)
    assert result.event_count == 4
    assert result.entity_revisions_verified == 3
    assert result.entities_verified == 2
    assert result.relation_revisions_verified == 1
    assert result.relations_verified == 1


def test_candidate_stream_audit_rejects_entity_event_with_relation_target_type():
    entity = entity_record("stream-target-kind", "Target Kind Entity")
    port = _entity_audit_port()
    _append_entity_audit_record(port, entity, 1, target_type="relation")

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="event payload record type or logical identity does not match its event target",
    ):
        audit_event_ledger_stream(port, port.head, page_size=1)


def test_candidate_stream_audit_rejects_entity_revision_fork():
    root = entity_record("stream-fork", "Root")
    child_a = entity_record("stream-fork", "Child A", supersedes=root["record_id"])
    child_b = entity_record("stream-fork", "Child B", supersedes=root["record_id"])
    port = _entity_audit_port()

    for number, record in enumerate((root, child_a, child_b), start=1):
        _append_entity_audit_record(port, record, number)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="candidate Entity Registry revision/endpoint audit failed",
    ):
        audit_event_ledger_stream(port, port.head, page_size=1)


def test_candidate_stream_audit_rejects_relation_with_missing_entity_endpoint():
    entity_a = entity_record("stream-only-entity", "Only Entity")
    relation = relation_record(
        entity_a["body"]["entity"]["entity_id"],
        "ent:" + "f" * 64,
    )
    port = _entity_audit_port()
    _append_entity_audit_record(port, entity_a, 1)
    _append_entity_audit_record(port, relation, 2)

    with pytest.raises(EventLedgerStreamAuditError, match="Entity Registry revision/endpoint audit failed"):
        audit_event_ledger_stream(port, port.head, page_size=1)


def test_candidate_stream_audit_rejects_entity_forward_supersedes_reference():
    root = entity_record("stream-forward-entity", "Root")
    child = entity_record(
        "stream-forward-entity",
        "Child",
        supersedes=root["record_id"],
    )
    port = _entity_audit_port()
    _append_entity_audit_record(port, child, 1)
    _append_entity_audit_record(port, root, 2)

    with pytest.raises(EventLedgerStreamAuditError, match="Entity Registry revision/endpoint audit failed"):
        audit_event_ledger_stream(port, port.head, page_size=1)

@pytest.mark.parametrize("record_kind", ["entity", "relation"])
def test_stream_auditor_snapshots_hostile_record_mappings_before_retaining_metadata(
    record_kind: str,
) -> None:
    from collections.abc import Mapping

    class HostileKey(str):
        def __hash__(self):
            raise AssertionError("caller key hash override must not run")

        def __eq__(self, other):
            raise AssertionError("caller key equality override must not run")

        def __ne__(self, other):
            raise AssertionError("caller key inequality override must not run")

    class HostileMapping(Mapping):
        def __init__(self, backing: dict) -> None:
            self.backing = backing
            self.lookups: list[str] = []

        def __iter__(self):
            for key in dict.keys(self.backing):
                yield HostileKey(key)

        def __len__(self) -> int:
            return 0

        def __getitem__(self, key):
            assert type(key) is str
            self.lookups.append(key)
            return dict.__getitem__(self.backing, key)

    first = entity_record("stream-hostile-first", "Synthetic First")
    second = entity_record("stream-hostile-second", "Synthetic Second")
    if record_kind == "entity":
        supplied = first
        expected_id = first["record_id"]
    else:
        supplied = relation_record(
            first["body"]["entity"]["entity_id"],
            second["body"]["entity"]["entity_id"],
        )
        expected_id = supplied["record_id"]

    class HostileText(str):
        def __hash__(self):
            raise AssertionError("record-kind hash override must not run")

        def __eq__(self, other):
            raise AssertionError("record-kind equality override must not run")

        def __ne__(self, other):
            raise AssertionError("record-kind inequality override must not run")

    supplied = dict(supplied)
    supplied["record_kind"] = HostileText(record_kind)
    body = dict(supplied["body"])
    hostile_body = HostileMapping(body)
    hostile_record = HostileMapping({**supplied, "body": hostile_body})

    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record(hostile_record)

    assert all(type(key) is str for key in hostile_record.lookups)
    assert all(type(key) is str for key in hostile_body.lookups)
    if record_kind == "entity":
        assert audit.entity_revision_count == 1
        assert audit._entities[0].record_id == expected_id
    else:
        assert audit.relation_revision_count == 1
        assert audit._relations[0].record_id == expected_id

def test_stream_auditor_snapshots_custom_mapping_before_non_registry_skip() -> None:
    from collections.abc import Mapping

    class OrderedMapping(Mapping):
        def __init__(self) -> None:
            self.iteration_started = False
            self.lookup_keys: list[str] = []
            self.values = {
                "format": "sfra.knowledge-record.v1",
                "record_kind": "claim",
                "label": "Synthetic claim",
                "content": "Synthetic non-registry record.",
            }

        def __iter__(self):
            self.iteration_started = True
            return iter(self.values)

        def __len__(self) -> int:
            return 0

        def __getitem__(self, key):
            assert self.iteration_started, (
                "custom Mapping values must not be read before bounded snapshot iteration"
            )
            assert type(key) is str
            self.lookup_keys.append(key)
            return self.values[key]

    record = OrderedMapping()
    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record(record)

    assert record.iteration_started
    assert record.lookup_keys == list(record.values)
    assert audit.entity_revision_count == 0
    assert audit.relation_revision_count == 0



def test_relation_revision_requires_one_complete_linear_history():
    entity_a = entity_record("relation-history-a", "A")
    entity_b = entity_record("relation-history-b", "B")
    source_id = entity_a["body"]["entity"]["entity_id"]
    target_id = entity_b["body"]["entity"]["entity_id"]

    root = relation_record(source_id, target_id, label="Root")
    child = relation_record(
        source_id,
        target_id,
        label="Child",
        supersedes=root["record_id"],
    )
    fork = relation_record(
        source_id,
        target_id,
        label="Fork",
        supersedes=root["record_id"],
    )
    forked = EntityRegistryStreamAudit()
    for item in (entity_a, entity_b, root, child, fork):
        forked.add_knowledge_record(item)
    with pytest.raises(EntityRegistryStreamAuditError, match="fork"):
        forked.validate()

    missing = relation_record(
        source_id,
        target_id,
        label="Missing predecessor",
        supersedes="sha256:" + "f" * 64,
    )
    missing_predecessor = EntityRegistryStreamAudit()
    for item in (entity_a, entity_b, missing):
        missing_predecessor.add_knowledge_record(item)
    with pytest.raises(EntityRegistryStreamAuditError, match="predecessor is missing"):
        missing_predecessor.validate()

    root_a = relation_record(source_id, target_id, label="Independent root A")
    root_b = relation_record(source_id, target_id, label="Independent root B")
    multiple_roots = EntityRegistryStreamAudit()
    for item in (entity_a, entity_b, root_a, root_b):
        multiple_roots.add_knowledge_record(item)
    with pytest.raises(EntityRegistryStreamAuditError, match="exactly one root"):
        multiple_roots.validate()



def test_relation_revision_limit_matches_authoritative_v1(monkeypatch):
    entity_a = entity_record("relation-limit-a", "A")
    entity_b = entity_record("relation-limit-b", "B")
    source_id = entity_a["body"]["entity"]["entity_id"]
    target_id = entity_b["body"]["entity"]["entity_id"]
    first = relation_record(source_id, target_id, label="First")
    second = relation_record(source_id, target_id, label="Second")

    monkeypatch.setattr(stream_audit, "_MAX_RELATIONS", 1)
    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record(first)
    with pytest.raises(EntityRegistryStreamAuditError, match="relation revision count exceeds"):
        audit.add_knowledge_record(second)
    assert audit.relation_revision_count == 1



def test_stream_auditor_snapshots_builtin_dict_with_hostile_str_subclass_key_before_dispatch() -> None:
    class HostileKey(str):
        def __eq__(self, _other):
            raise AssertionError("caller-defined key equality must not run")

        __hash__ = str.__hash__

    source = entity_record("hostile-dict-key", "Hostile Dict Key")
    supplied = {
        HostileKey(key) if key == "record_kind" else key: value
        for key, value in source.items()
    }

    audit = EntityRegistryStreamAudit()
    audit.add_knowledge_record(supplied)

    assert audit.entity_revision_count == 1
    assert audit._entities[0].record_id == source["record_id"]


def test_stream_auditor_does_not_skip_duplicate_normalized_record_kind_keys() -> None:
    class ShadowRecordKind(str):
        def __hash__(self):
            # Keep this key distinct from the equal builtin str key so both
            # entries can coexist in one dict without invoking __eq__.
            return str.__hash__(self) + 1

        def __eq__(self, _other):
            raise AssertionError("caller-defined key equality must not run")

    source = entity_record("duplicate-record-kind", "Duplicate Record Kind")
    supplied = {
        key: value
        for key, value in source.items()
        if key != "record_kind"
    }
    supplied[ShadowRecordKind("record_kind")] = "note"
    supplied["record_kind"] = "entity"

    assert len(supplied) == len(source) + 1

    audit = EntityRegistryStreamAudit()
    with pytest.raises(
        EntityRegistryStreamAuditError,
        match="duplicate keys after canonical normalization",
    ):
        audit.add_knowledge_record(supplied)

    assert audit.entity_revision_count == 0
    assert audit.relation_revision_count == 0


def test_entity_registry_stream_tracks_only_prior_typed_target_ids():
    entity_a = entity_record("facet-target-a", "Synthetic A")
    entity_b = entity_record("facet-target-b", "Synthetic B")
    entity_a_id = entity_a["body"]["entity"]["entity_id"]
    entity_b_id = entity_b["body"]["entity"]["entity_id"]
    edge = relation_record(entity_a_id, entity_b_id)
    relation_id = edge["body"]["relation"]["relation_id"]

    audit = EntityRegistryStreamAudit()
    assert not audit.contains_entity(entity_a_id)
    assert not audit.contains_relation(relation_id)
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="entity target is missing from prior Entity Registry events",
    ):
        _validate_facet_assignment_registry_target(
            {"target_type": "entity", "target_id": entity_a_id},
            audit,
        )

    audit.add_knowledge_record(entity_a)
    assert audit.contains_entity(entity_a_id)
    assert not audit.contains_entity(entity_b_id)
    assert not audit.contains_relation(relation_id)

    audit.add_knowledge_record(entity_b)
    audit.add_knowledge_record(edge)
    assert audit.contains_relation(relation_id)

    _validate_facet_assignment_registry_target(
        {"target_type": "entity", "target_id": entity_a_id},
        audit,
    )
    _validate_facet_assignment_registry_target(
        {"target_type": "relation", "target_id": relation_id},
        audit,
    )
    _validate_facet_assignment_registry_target(
        {"target_type": "artifact", "target_id": "sha256:" + "a" * 64},
        audit,
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="entity target is missing from prior Entity Registry events",
    ):
        _validate_facet_assignment_registry_target(
            {"target_type": "entity", "target_id": "ent:" + "f" * 64},
            audit,
        )
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="relation target is missing from prior Entity Registry events",
    ):
        _validate_facet_assignment_registry_target(
            {"target_type": "relation", "target_id": "rel:" + "f" * 64},
            audit,
        )


def test_facet_assignment_registry_target_rejects_hostile_scalar_subclasses():
    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-defined __hash__ must not run")

    audit = EntityRegistryStreamAudit()
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="target identity is malformed",
    ):
        _validate_facet_assignment_registry_target(
            {"target_type": "entity", "target_id": HostileString("ent:" + "f" * 64)},
            audit,
        )


def test_facet_assignment_target_guard_rejects_malformed_or_missing_identity():
    audit = EntityRegistryStreamAudit()
    targets = [
        None,
        [],
        "entity",
        {"target_type": "entity"},
        {"target_type": "relation"},
    ]
    for target in targets:
        with pytest.raises(EventLedgerStreamAuditError):
            _validate_facet_assignment_registry_target(target, audit)


def test_invalid_registry_record_does_not_enter_membership_index(monkeypatch):
    def reject(_record):
        raise stream_audit.EntityRegistryValidationError("synthetic invalid record")

    monkeypatch.setattr(stream_audit, "validate_entity_record", reject)
    audit = EntityRegistryStreamAudit()
    invalid = entity_record("membership-invalid", "Invalid")
    expected_id = invalid["body"]["entity"]["entity_id"]

    with pytest.raises(EntityRegistryStreamAuditError, match="identity record is invalid"):
        audit.add_knowledge_record(invalid)

    assert audit.entity_revision_count == 0
    assert not audit.contains_entity(expected_id)



def test_entity_registry_stream_tracks_exact_prior_typed_revision_digests():
    entity_a = entity_record("digest-entity-a", "Synthetic digest Entity A")
    entity_b = entity_record("digest-entity-b", "Synthetic digest Entity B")
    entity_a_id = entity_a["body"]["entity"]["entity_id"]
    entity_b_id = entity_b["body"]["entity"]["entity_id"]
    entity_a_sha = content_digest(canonical_json_bytes(entity_a))
    entity_b_sha = content_digest(canonical_json_bytes(entity_b))
    relation = relation_record(entity_a_id, entity_b_id)
    relation_id = relation["body"]["relation"]["relation_id"]
    relation_sha = content_digest(canonical_json_bytes(relation))

    audit = EntityRegistryStreamAudit()
    assert not audit.contains_entity_revision(entity_a_id, entity_a_sha)
    with pytest.raises(
        EntityRegistryStreamAuditError,
        match="object digest is malformed",
    ):
        audit.add_knowledge_record(entity_a, object_sha256="sha256:not-a-digest")
    assert audit.entity_revision_count == 0

    audit.add_knowledge_record(entity_a, object_sha256=entity_a_sha)
    assert audit.contains_entity(entity_a_id)
    assert audit.contains_entity_revision(entity_a_id, entity_a_sha)
    assert not audit.contains_entity_revision(entity_a_id, entity_b_sha)
    assert not audit.contains_relation_revision(relation_id, relation_sha)

    audit.add_knowledge_record(entity_b, object_sha256=entity_b_sha)
    audit.add_knowledge_record(relation, object_sha256=relation_sha)
    assert audit.contains_relation(relation_id)
    assert audit.contains_relation_revision(relation_id, relation_sha)

    _validate_facet_assignment_registry_target(
        {
            "target_type": "entity",
            "target_id": entity_a_id,
            "content_hash": entity_a_sha,
        },
        audit,
    )
    _validate_facet_assignment_registry_target(
        {
            "target_type": "relation",
            "target_id": relation_id,
            "content_hash": relation_sha,
        },
        audit,
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="entity target content hash does not match a prior immutable Entity revision",
    ):
        _validate_facet_assignment_registry_target(
            {
                "target_type": "entity",
                "target_id": entity_a_id,
                "content_hash": entity_b_sha,
            },
            audit,
        )
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="relation target content hash does not match a prior immutable Relation revision",
    ):
        _validate_facet_assignment_registry_target(
            {
                "target_type": "relation",
                "target_id": relation_id,
                "content_hash": entity_a_sha,
            },
            audit,
        )

    # Hashless legacy V1/V2 targets remain readable.
    _validate_facet_assignment_registry_target(
        {"target_type": "entity", "target_id": entity_a_id},
        audit,
    )
    _validate_facet_assignment_registry_target(
        {"target_type": "relation", "target_id": relation_id},
        audit,
    )
