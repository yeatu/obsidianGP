from __future__ import annotations

import json

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.entity_registry import (
    EntityRegistryValidationError,
    entity_id_for,
    relation_id_for,
)
from sfra_memory.reader import MemoryReader
from sfra_memory.store import MemorySchemaError, MemoryStore
from sfra_memory.github_gitdata import BranchConflict

BRANCH = "sfra-memory"
CATALOGUE = "memory/v1/catalogue/current.json"
LEDGER = "memory/v1/ledger/HEAD.json"
KNOWLEDGE_SCHEMA = "memory/v1/schemas/knowledge-record.schema.json"
TAXONOMY_PATH = "memory/v1/taxonomy/core-v1.json"
HEAD_0 = "0" * 40
CREATED_AT = "2026-12-09T12:00:00Z"


KNOWLEDGE_RECORD_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "format", "schema_version", "record_id", "record_kind",
        "created_at", "source", "body", "facet_assignments",
    ],
    "properties": {
        "format": {"const": "sfra.knowledge-record.v1"},
        "schema_version": {"const": 1},
        "record_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
        "record_kind": {
            "enum": [
                "document_identity", "node_identity", "entity", "claim",
                "relation", "knowledge_note", "source_observation",
            ]
        },
        "created_at": {"type": "string", "format": "date-time"},
        "source": {"type": ["object", "null"]},
        "body": {
            "type": "object",
            "additionalProperties": True,
            "required": ["label", "content"],
            "properties": {"label": {"type": "string"}, "content": {"type": "string"}},
        },
        "facet_assignments": {
            "type": "array",
            "items": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
        },
        "provenance": {"type": "array"},
        "supersedes": {"type": ["string", "null"], "pattern": "^sha256:[0-9a-f]{64}$"},
    },
}


def _taxonomy():
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 1,
        "status": "draft",
        "facets": [{
            "facet_id": "subject",
            "parent_id": None,
            "label": "Subject",
            "definition": "Entity subject type.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{"value_id": "subject.person", "label": "Person"}],
            "applies_to": ["entity"],
            "cardinality": "many",
        }],
    }


class EntityMemoryPort:
    def __init__(self):
        taxonomy = _taxonomy()
        taxonomy_raw = canonical_json_bytes(taxonomy)
        taxonomy_digest = content_digest(taxonomy_raw)
        self.head = HEAD_0
        self.snapshots = {
            HEAD_0: {
                CATALOGUE: canonical_json_bytes({
                    "format": "sfra.memory.catalogue.v1",
                    "schema_version": 1,
                    "generation": 0,
                    "branch": BRANCH,
                    "root": "memory/v1",
                    "taxonomy": {
                        "taxonomy_id": "sfra.core",
                        "version": 1,
                        "path": TAXONOMY_PATH,
                        "sha256": taxonomy_digest,
                        "status": "draft",
                    },
                    "source_snapshots": [],
                    "computation_artifacts": [],
                    "knowledge_records": [],
                    "interaction_records": [],
                    "facet_assignments": [],
                    "event_head": None,
                    "updated_at": None,
                }),
                LEDGER: canonical_json_bytes({
                    "format": "sfra.memory.event-head.v1",
                    "schema_version": 1,
                    "sequence": 0,
                    "event_id": None,
                    "event_sha256": None,
                    "previous_event_sha256": None,
                }),
                KNOWLEDGE_SCHEMA: canonical_json_bytes(KNOWLEDGE_RECORD_SCHEMA),
                TAXONOMY_PATH: taxonomy_raw,
            }
        }
        self.commits = 0

    def branch_head(self, branch=BRANCH):
        assert branch == BRANCH
        return self.head

    def read_file(self, commit_sha, path):
        return self.snapshots[commit_sha].get(path)

    def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
        assert branch == BRANCH
        if expected_head != self.head:
            raise BranchConflict("stale branch head")
        next_sha = f"{self.commits + 1:040x}"
        next_snapshot = dict(self.snapshots[self.head])
        next_snapshot.update(updates)
        self.snapshots[next_sha] = next_snapshot
        self.head = next_sha
        self.commits += 1
        return next_sha


def _entity_record(namespace, entity_type, identity_key, label, aliases=(), *, supersedes=None):
    identity = {
        "namespace": namespace,
        "entity_type": entity_type,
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
        "created_at": CREATED_AT,
        "source": None,
        "body": {
            "label": label,
            "content": "Synthetic entity fixture.",
            "entity": entity,
        },
        "facet_assignments": [],
        "provenance": [{"origin": "synthetic_fixture"}],
    }
    if supersedes is not None:
        record["supersedes"] = supersedes
    record["record_id"] = logical_record_id(record, "record_id")
    return record


def _relation_record(relation_type, source_entity_id, target_entity_id, qualifiers=None, *, supersedes=None):
    qualifiers = qualifiers or {}
    relation = {
        "relation_id": relation_id_for(
            relation_type,
            source_entity_id,
            target_entity_id,
            qualifiers,
        ),
        "relation_type": relation_type,
        "source_entity_id": source_entity_id,
        "target_entity_id": target_entity_id,
        "qualifiers": qualifiers,
    }
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "relation",
        "created_at": CREATED_AT,
        "source": None,
        "body": {
            "label": f"Synthetic {relation_type} relation",
            "content": "Synthetic relationship fixture.",
            "relation": relation,
        },
        "facet_assignments": [],
        "provenance": [{"origin": "synthetic_fixture"}],
    }
    if supersedes is not None:
        record["supersedes"] = supersedes
    record["record_id"] = logical_record_id(record, "record_id")
    return record


def _append(store, record, event_id, target_type):
    return store.append_record(
        record,
        record_kind="knowledge_record",
        event_id=event_id,
        actor_type="system",
        actor_id="synthetic-test",
        created_at=CREATED_AT,
        target_type=target_type,
    )


def test_relation_id_uses_builtin_keys_and_values_for_custom_qualifier_mapping() -> None:
    from collections.abc import Mapping

    class HostileKey(str):
        def __hash__(self):
            raise AssertionError("qualifier key hash override must not run")

        def __eq__(self, other):
            raise AssertionError("qualifier key equality override must not run")

        def __ne__(self, other):
            raise AssertionError("qualifier key inequality override must not run")

    class HostileValue(str):
        def __len__(self):
            raise AssertionError("qualifier value length override must not run")

        def __iter__(self):
            raise AssertionError("qualifier value iteration override must not run")

    class HostileQualifiers(Mapping):
        def __init__(self) -> None:
            self.key = HostileKey("confidence")
            self.lookups = []

        def __iter__(self):
            yield self.key

        def __len__(self) -> int:
            # Deliberately under-report: the bounded snapshot must count iteration.
            return 0

        def __getitem__(self, key):
            assert type(key) is str
            assert key == "confidence"
            self.lookups.append(key)
            return HostileValue("high")

    qualifiers = HostileQualifiers()
    observed = relation_id_for(
        "member_of",
        "ent:" + "a" * 64,
        "ent:" + "b" * 64,
        qualifiers,
    )
    expected = relation_id_for(
        "member_of",
        "ent:" + "a" * 64,
        "ent:" + "b" * 64,
        {"confidence": "high"},
    )

    assert observed == expected
    assert qualifiers.lookups == ["confidence"]
    assert type(qualifiers.lookups[0]) is str


def test_relation_id_bounds_actual_qualifier_iteration_not_mapping_length(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.entity_registry as entity_module

    monkeypatch.setattr(entity_module, "_MAX_QUALIFIERS", 2)

    class UnderreportedQualifiers(Mapping):
        def __init__(self) -> None:
            self.lookups = []

        def __iter__(self):
            yield "first"
            yield "second"
            yield "third"

        def __len__(self) -> int:
            return 0

        def __getitem__(self, key):
            self.lookups.append(key)
            return "synthetic"

    qualifiers = UnderreportedQualifiers()
    with pytest.raises(
        EntityRegistryValidationError,
        match="relation qualifiers must be a bounded object",
    ):
        relation_id_for(
            "member_of",
            "ent:" + "a" * 64,
            "ent:" + "b" * 64,
            qualifiers,
        )

    assert qualifiers.lookups == ["first", "second"]


def test_relation_id_normalizes_integer_and_float_subclass_qualifier_values() -> None:
    from collections.abc import Mapping

    class HostileInteger(int):
        def __int__(self):
            raise AssertionError("integer subclass conversion override must not run")

    class HostileFloat(float):
        def __float__(self):
            raise AssertionError("float subclass conversion override must not run")

    class NumericQualifiers(Mapping):
        def __iter__(self):
            yield "count"
            yield "weight"

        def __len__(self) -> int:
            return 2

        def __getitem__(self, key):
            assert type(key) is str
            if key == "count":
                return HostileInteger(7)
            if key == "weight":
                return HostileFloat(1.25)
            raise KeyError(key)

    observed = relation_id_for(
        "member_of",
        "ent:" + "a" * 64,
        "ent:" + "b" * 64,
        NumericQualifiers(),
    )
    expected = relation_id_for(
        "member_of",
        "ent:" + "a" * 64,
        "ent:" + "b" * 64,
        {"count": 7, "weight": 1.25},
    )
    assert observed == expected


def test_relation_id_normalizes_hostile_endpoint_string_subclasses() -> None:
    class HostileText(str):
        def __len__(self):
            raise AssertionError("endpoint string length override must not run")

        def __eq__(self, other):
            raise AssertionError("endpoint string equality override must not run")

        def __ne__(self, other):
            raise AssertionError("endpoint string inequality override must not run")

    source_id = "ent:" + "a" * 64
    target_id = "ent:" + "b" * 64
    observed = relation_id_for(
        HostileText("member_of"),
        HostileText(source_id),
        HostileText(target_id),
        {"confidence": "high"},
    )
    expected = relation_id_for(
        "member_of",
        source_id,
        target_id,
        {"confidence": "high"},
    )
    assert observed == expected


def test_entity_record_validator_snapshots_hostile_nested_mappings() -> None:
    from collections.abc import Mapping
    from sfra_memory.entity_registry import validate_entity_record

    class HostileKey(str):
        @property
        def __class__(self):
            raise AssertionError("caller-controlled string key __class__ must not be read")

        def __hash__(self):
            raise AssertionError("caller key hash override must not run")

        def __eq__(self, other):
            raise AssertionError("caller key equality override must not run")

        def __ne__(self, other):
            raise AssertionError("caller key inequality override must not run")

    class HostileMapping(Mapping):
        @property
        def __class__(self):
            raise AssertionError("caller-controlled mapping __class__ must not be read")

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

    record = _entity_record(
        "sfra",
        "person",
        "fixture/person/hostile-mapping",
        "Synthetic Mapping Person",
        [{"value": "Synthetic Alias", "kind": "alternate"}],
    )
    entity = dict(record["body"]["entity"])
    entity["aliases"] = [HostileMapping(dict(entity["aliases"][0]))]
    body = dict(record["body"])
    body["entity"] = HostileMapping(entity)
    hostile_record = HostileMapping({**record, "body": HostileMapping(body)})

    validated = validate_entity_record(hostile_record)
    assert type(validated) is dict
    assert type(validated["aliases"][0]) is dict
    assert validated["entity_id"] == record["body"]["entity"]["entity_id"]
    assert hostile_record.lookups
    assert all(type(key) is str for key in hostile_record.lookups)



def test_entity_registry_normalizes_hostile_alias_string_without_instance_class_lookup() -> None:
    from sfra_memory.entity_registry import normalize_alias

    class HostileText(str):
        @property
        def __class__(self):
            raise AssertionError("caller-controlled alias __class__ must not be read")

        def __len__(self):
            raise AssertionError("caller-controlled alias __len__ must not be read")

        def strip(self, *args, **kwargs):
            raise AssertionError("caller-controlled alias strip must not be read")

        def __iter__(self):
            raise AssertionError("caller-controlled alias iterator must not be read")

    assert normalize_alias(HostileText("Synthetic Alias")) == "synthetic alias"

def test_relation_record_validator_snapshots_hostile_qualifier_mappings() -> None:
    from collections.abc import Mapping
    from sfra_memory.entity_registry import validate_relation_record

    class HostileKey(str):
        @property
        def __class__(self):
            raise AssertionError("caller-controlled relation key __class__ must not be read")

        def __hash__(self):
            raise AssertionError("caller key hash override must not run")

        def __eq__(self, other):
            raise AssertionError("caller key equality override must not run")

        def __ne__(self, other):
            raise AssertionError("caller key inequality override must not run")

    class HostileMapping(Mapping):
        @property
        def __class__(self):
            raise AssertionError("caller-controlled relation mapping __class__ must not be read")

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

    record = _relation_record(
        "member_of",
        "ent:" + "a" * 64,
        "ent:" + "b" * 64,
        {"confidence": "high"},
    )
    relation = dict(record["body"]["relation"])
    relation["qualifiers"] = HostileMapping(dict(relation["qualifiers"]))
    body = dict(record["body"])
    body["relation"] = HostileMapping(relation)
    hostile_record = HostileMapping({**record, "body": HostileMapping(body)})

    validated = validate_relation_record(hostile_record)
    assert type(validated) is dict
    assert type(validated["qualifiers"]) is dict
    assert validated["relation_id"] == record["body"]["relation"]["relation_id"]
    assert hostile_record.lookups
    assert all(type(key) is str for key in hostile_record.lookups)


def test_entity_record_snapshot_rejects_over_budget_mapping_before_extra_lookup(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.entity_registry as entity_module

    monkeypatch.setattr(entity_module, "_MAX_REGISTRY_JSON_ITEMS", 4)

    class OversizedMapping(Mapping):
        def __init__(self) -> None:
            self.read_keys: list[str] = []

        def __iter__(self):
            yield "format"
            yield "record_kind"
            yield "record_id"
            yield "body"
            yield "overflow"

        def __len__(self) -> int:
            return 0

        def __getitem__(self, key):
            self.read_keys.append(key)
            return "synthetic"

    mapping = OversizedMapping()
    with pytest.raises(
        EntityRegistryValidationError,
        match="JSON item-count limit",
    ):
        entity_module._snapshot_registry_record(
            mapping,
            label="synthetic record",
        )
    assert mapping.read_keys == ["format", "record_kind", "record_id"]


def test_entity_record_snapshot_rejects_excessive_json_depth_before_hashing() -> None:
    from sfra_memory.entity_registry import validate_entity_record

    record = _entity_record(
        "sfra",
        "person",
        "fixture/person/deep",
        "Synthetic Deep Person",
    )
    nested: dict[str, object] = {"leaf": "synthetic"}
    for _ in range(80):
        nested = {"value": nested}
    record["body"]["extra"] = nested

    with pytest.raises(
        EntityRegistryValidationError,
        match="JSON nesting limit",
    ):
        validate_entity_record(record)


def test_build_entity_registry_snapshots_list_subclasses_with_builtin_accessors() -> None:
    from sfra_memory.entity_registry import build_entity_registry

    class HostileRecordList(list):
        @property
        def __class__(self):
            raise AssertionError("caller-controlled record-list __class__ must not be read")

        def __iter__(self):
            raise AssertionError("caller list iterator override must not run")

        def __len__(self):
            raise AssertionError("caller list length override must not run")

        def __getitem__(self, index):
            raise AssertionError("caller list index override must not run")

    record = _entity_record(
        "sfra",
        "person",
        "fixture/person/hostile-sequence",
        "Synthetic Sequence Person",
    )
    registry = build_entity_registry(HostileRecordList([record]))
    entity_id = record["body"]["entity"]["entity_id"]

    assert list(registry["entities"]) == [entity_id]
    assert registry["entities"][entity_id]["record_id"] == record["record_id"]
    assert registry["relations"] == {}


def test_entity_identity_is_stable_across_label_and_alias_revisions():
    first_id = entity_id_for("sfra", "person", "fixture/person/001")
    second_id = entity_id_for("sfra", "person", "fixture/person/001")
    changed_label_id = entity_id_for("sfra", "person", "fixture/person/001")

    assert first_id == second_id == changed_label_id
    assert first_id.startswith("ent:")
    assert len(first_id) == 68


def test_entity_revision_and_alias_lookup_are_exact_and_ambiguous_names_are_not_guessed():
    port = EntityMemoryPort()
    store = MemoryStore(port)
    first = _entity_record(
        "sfra", "person", "fixture/person/001", "Synthetic Ada",
        [{"value": "A. Example", "kind": "short", "language": "en"}],
    )
    second = _entity_record(
        "sfra", "person", "fixture/person/002", "Synthetic Bob",
        [{"value": "Common Alias", "kind": "alternate"}],
    )
    _append(store, first, "entity-ada-v1", "entity")
    _append(store, second, "entity-bob-v1", "entity")

    revised = _entity_record(
        "sfra", "person", "fixture/person/001", "Synthetic Ada Lovelace",
        [
            {"value": "Synthetic Ada", "kind": "former", "language": "en"},
            {"value": "A. Example", "kind": "short", "language": "en"},
            {"value": "Common Alias", "kind": "alternate"},
        ],
        supersedes=first["record_id"],
    )
    result = _append(store, revised, "entity-ada-v2", "entity")

    reader = MemoryReader(port)
    registry = reader.list_entity_registry(commit_sha=result.commit_sha)
    assert registry["entity_count"] == 2
    assert registry["relation_count"] == 0
    ada_id = first["body"]["entity"]["entity_id"]
    ada = next(item for item in registry["entities"] if item["entity_id"] == ada_id)
    assert ada["record_id"] == revised["record_id"]
    assert ada["entity"]["preferred_label"] == "Synthetic Ada Lovelace"

    exact = reader.resolve_entity(ada_id, commit_sha=result.commit_sha)
    assert exact["status"] == "resolved"
    assert exact["candidates"][0]["entity_id"] == ada_id

    alias = reader.resolve_entity("  A. EXAMPLE  ", language="en", commit_sha=result.commit_sha)
    assert alias["status"] == "resolved"
    assert alias["candidates"][0]["entity_id"] == ada_id

    ambiguous = reader.resolve_entity("Common Alias", commit_sha=result.commit_sha)
    assert ambiguous["status"] == "ambiguous"
    assert ambiguous["match_count"] == 2
    assert [item["entity_id"] for item in ambiguous["candidates"]] == sorted([
        first["body"]["entity"]["entity_id"],
        second["body"]["entity"]["entity_id"],
    ])


def test_entity_update_must_supersede_exact_current_revision():
    port = EntityMemoryPort()
    store = MemoryStore(port)
    first = _entity_record("sfra", "person", "fixture/person/003", "Synthetic Person")
    _append(store, first, "entity-person-003-v1", "entity")
    before = port.head

    invalid = _entity_record(
        "sfra", "person", "fixture/person/003", "Changed Without Supersedes"
    )
    with pytest.raises(MemorySchemaError, match="entity identity or relation"):
        _append(store, invalid, "entity-person-003-invalid", "entity")

    assert port.head == before
    assert port.commits == 1


def test_relation_links_resolve_both_endpoints_and_allow_graph_cycles_without_hash_cycles():
    port = EntityMemoryPort()
    store = MemoryStore(port)
    alice = _entity_record("sfra", "person", "fixture/person/alice", "Synthetic Alice")
    bob = _entity_record("sfra", "person", "fixture/person/bob", "Synthetic Bob")
    alice_id = alice["body"]["entity"]["entity_id"]
    bob_id = bob["body"]["entity"]["entity_id"]
    _append(store, alice, "entity-alice-v1", "entity")
    _append(store, bob, "entity-bob-v1", "entity")

    edge_a_to_b = _relation_record("member_of", alice_id, bob_id, {"role": "synthetic"})
    edge_b_to_a = _relation_record("member_of", bob_id, alice_id, {"role": "synthetic"})
    first_edge = _append(store, edge_a_to_b, "relation-alice-bob", "relation")
    final_edge = _append(store, edge_b_to_a, "relation-bob-alice", "relation")

    reader = MemoryReader(port)
    outgoing = reader.list_entity_relations(alice_id, direction="outgoing", commit_sha=final_edge.commit_sha)
    assert outgoing["match_count"] == 1
    assert outgoing["relations"][0]["target"]["entity_id"] == bob_id

    incoming = reader.list_entity_relations(alice_id, direction="incoming", commit_sha=final_edge.commit_sha)
    assert incoming["match_count"] == 1
    assert incoming["relations"][0]["source"]["entity_id"] == bob_id

    all_edges = reader.list_entity_relations(commit_sha=final_edge.commit_sha)
    assert all_edges["match_count"] == 2
    for edge in all_edges["relations"]:
        assert edge["relation_id"].startswith("rel:")
        assert edge["object_sha256"].startswith("sha256:")
        assert edge["relation_id"] != edge["object_sha256"]
        assert edge["source"]["entity_id"].startswith("ent:")
        assert edge["target"]["entity_id"].startswith("ent:")


def test_relation_write_rejects_missing_endpoint_without_branch_mutation():
    port = EntityMemoryPort()
    store = MemoryStore(port)
    entity = _entity_record("sfra", "person", "fixture/person/004", "Synthetic Person")
    _append(store, entity, "entity-person-004-v1", "entity")
    before = port.head

    relation = _relation_record(
        "member_of",
        entity["body"]["entity"]["entity_id"],
        entity_id_for("sfra", "organization", "missing/organization/001"),
    )
    with pytest.raises(MemorySchemaError, match="entity identity or relation"):
        _append(store, relation, "relation-with-missing-endpoint", "relation")

    assert port.head == before
    assert port.commits == 1


def test_reader_rejects_orphaned_relation_in_exact_snapshot():
    port = EntityMemoryPort()
    store = MemoryStore(port)
    entity = _entity_record("sfra", "person", "fixture/person/005", "Synthetic Person")
    _append(store, entity, "entity-person-005-v1", "entity")
    relation = _relation_record(
        "member_of",
        entity["body"]["entity"]["entity_id"],
        entity_id_for("sfra", "organization", "missing/organization/002"),
    )
    # Simulate a corrupt historical snapshot bypassing the guarded writer.
    relation_id = relation["record_id"]
    relation_sha = content_digest(canonical_json_bytes(relation))
    relation_path = f"memory/v1/objects/sha256/{relation_sha.split(':', 1)[1]}.json"
    old_snapshot = port.snapshots[port.head]
    catalogue = json.loads(old_snapshot[CATALOGUE])
    catalogue["knowledge_records"].append(relation_sha)
    port.snapshots[port.head] = {
        **old_snapshot,
        relation_path: canonical_json_bytes(relation),
        CATALOGUE: canonical_json_bytes(catalogue),
    }
    with pytest.raises(Exception, match="entity registry|relation link"):
        MemoryReader(port).list_entity_registry(commit_sha=port.head)


@pytest.mark.parametrize("container_kind", ["mapping", "list"])
def test_registry_record_snapshot_rechecks_nested_containers_after_later_mapping_callbacks(
    container_kind: str,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.entity_registry as entity_module

    if container_kind == "mapping":
        shared: dict[str, object] = {"value": "before"}

        class Mutator(Mapping):
            def __iter__(self):
                yield "trigger"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                dict.__setitem__(shared, "value", "after")
                return "mutation completed"

        expected_message = "mapping changed during normalization"
    else:
        shared_list: list[object] = ["before"]

        class Mutator(Mapping):
            def __iter__(self):
                yield "trigger"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                list.__setitem__(shared_list, 0, "after")
                return "mutation completed"

        expected_message = "array changed during normalization"

    supplied = {
        "body": {
            "first": shared if container_kind == "mapping" else shared_list,
            "mutator": Mutator(),
            "second": shared if container_kind == "mapping" else shared_list,
        }
    }

    with pytest.raises(EntityRegistryValidationError, match=expected_message):
        entity_module._snapshot_registry_record(
            supplied,
            label="synthetic torn registry record",
        )


@pytest.mark.parametrize("container_kind", ["mapping", "list"])
def test_registry_record_sequence_rechecks_earlier_records_after_later_callbacks(
    container_kind: str,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.entity_registry as entity_module

    if container_kind == "mapping":
        shared: dict[str, object] = {"value": "before"}

        class Mutator(Mapping):
            def __iter__(self):
                yield "trigger"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                dict.__setitem__(shared, "value", "after")
                return "mutation completed"

        expected_message = "mapping changed during normalization"
    else:
        shared_list: list[object] = ["before"]

        class Mutator(Mapping):
            def __iter__(self):
                yield "trigger"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                list.__setitem__(shared_list, 0, "after")
                return "mutation completed"

        expected_message = "array changed during normalization"

    records = [
        {
            "first": shared if container_kind == "mapping" else shared_list,
            "second": shared if container_kind == "mapping" else shared_list,
        },
        {"mutator": Mutator()},
    ]

    with pytest.raises(EntityRegistryValidationError, match=expected_message):
        entity_module._snapshot_registry_record_sequence(
            records,
            label="synthetic registry record sequence",
        )


@pytest.mark.parametrize(
    ("container_kind", "wrap", "empty"),
    [
        ("mapping", lambda child: {"value": child}, {}),
        ("list", lambda child: [child], []),
        ("tuple", lambda child: (child,), ()),
    ],
)
def test_registry_json_snapshot_matches_store_container_depth_boundary(
    container_kind: str,
    wrap,
    empty,
) -> None:
    import sfra_memory.entity_registry as entity_module

    maximum_depth = entity_module._MAX_REGISTRY_JSON_DEPTH

    accepted = "leaf"
    for _ in range(maximum_depth):
        accepted = wrap(accepted)

    normalized, _byte_size = entity_module._snapshot_registry_json_value(
        accepted,
        label=f"synthetic {container_kind} depth boundary",
    )
    assert normalized is not None

    # Start with an empty container at depth 0, then add 64 wrappers.
    # This places another container at depth 64, which must be rejected.
    rejected = empty
    for _ in range(maximum_depth):
        rejected = wrap(rejected)

    with pytest.raises(
        EntityRegistryValidationError,
        match="JSON nesting limit",
    ):
        entity_module._snapshot_registry_json_value(
            rejected,
            label=f"synthetic {container_kind} over-depth boundary",
        )


def test_build_entity_registry_rejects_later_record_mutating_earlier_alias_snapshot() -> None:
    from collections.abc import Mapping
    from sfra_memory.entity_registry import build_entity_registry

    first = _entity_record(
        "sfra",
        "person",
        "fixture/person/registry-sequence-snapshot-first",
        "Synthetic First Person",
        [{"value": "First Alias", "kind": "alternate"}],
    )
    second = _entity_record(
        "sfra",
        "person",
        "fixture/person/registry-sequence-snapshot-second",
        "Synthetic Second Person",
    )
    first_aliases = first["body"]["entity"]["aliases"]
    second_backing = dict(second)

    class MutatingSecondRecord(Mapping):
        def __iter__(self):
            return iter(second_backing)

        def __len__(self):
            raise AssertionError("caller-defined record length must not run")

        def __getitem__(self, key):
            assert type(key) is str
            if key == "body":
                list.__setitem__(
                    first_aliases,
                    0,
                    {"value": "Changed Alias", "kind": "alternate"},
                )
            return second_backing[key]

    with pytest.raises(
        EntityRegistryValidationError,
        match="array changed during normalization",
    ):
        build_entity_registry([first, MutatingSecondRecord()])

def test_entity_registry_preflights_oversized_string_subclasses_before_copy() -> None:
    import tracemalloc
    from collections.abc import Mapping
    import sfra_memory.entity_registry as registry_module

    class HostileText(str):
        def __len__(self):
            raise AssertionError("caller-defined string length must not run")

        def __iter__(self):
            raise AssertionError("caller-defined string iterator must not run")

        def strip(self, *args, **kwargs):
            raise AssertionError("caller-defined string strip must not run")

    # Allocate the caller-owned input before tracing: the regression measures
    # only work performed by validation, not construction of its input.
    oversized = HostileText("x" * 4_000_000)

    class Qualifiers(Mapping):
        def __init__(self, key: str, value: str) -> None:
            self.key = key
            self.value = value

        def __iter__(self):
            yield self.key

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key):
            assert type(key) is str
            return self.value

    def peak_for(call) -> int:
        was_tracing = tracemalloc.is_tracing()
        if not was_tracing:
            tracemalloc.start()
        else:
            tracemalloc.reset_peak()
        baseline, _peak = tracemalloc.get_traced_memory()
        try:
            with pytest.raises(EntityRegistryValidationError):
                call()
            _current, peak = tracemalloc.get_traced_memory()
            return max(0, peak - baseline)
        finally:
            if not was_tracing:
                tracemalloc.stop()

    # Keys must be rejected before str.__str__ creates a full builtin copy.
    key_peak = peak_for(
        lambda: relation_id_for(
            "member_of",
            "ent:" + "a" * 64,
            "ent:" + "b" * 64,
            Qualifiers(oversized, "value"),
        )
    )
    assert key_peak < 1_000_000

    # Qualifier values have the same 512-character contract and must be
    # size-checked before copying the supplied str subclass.
    value_peak = peak_for(
        lambda: relation_id_for(
            "member_of",
            "ent:" + "a" * 64,
            "ent:" + "b" * 64,
            Qualifiers("confidence", oversized),
        )
    )
    assert value_peak < 1_000_000

    # Alias queries also pass through the public normalizer; oversized user
    # input is rejected before NFKC/case-fold creates another large string.
    alias_peak = peak_for(lambda: registry_module.alias_candidates({}, oversized))
    assert alias_peak < 1_000_000

def test_alias_candidates_snapshots_hostile_entity_mapping_and_filter_strings() -> None:
    from collections.abc import Mapping
    from sfra_memory.entity_registry import alias_candidates, build_entity_registry

    class HostileString(str):
        def __hash__(self):
            raise AssertionError("alias lookup string hash override must not run")

        def __eq__(self, other):
            raise AssertionError("alias lookup string equality override must not run")

        def __ne__(self, other):
            raise AssertionError("alias lookup string inequality override must not run")

        def lower(self):
            raise AssertionError("alias language lower override must not run")

    class HostileEntities(Mapping):
        def __init__(self, backing: dict) -> None:
            self.backing = backing
            self.lookups: list[str] = []

        def __iter__(self):
            for key in dict.keys(self.backing):
                yield HostileString(key)

        def __len__(self) -> int:
            return 0

        def __getitem__(self, key):
            assert type(key) is str
            self.lookups.append(key)
            return dict.__getitem__(self.backing, key)

    record = _entity_record(
        "sfra",
        "person",
        "fixture/person/hostile-alias-map",
        "Synthetic Person",
        [{"value": "Synthetic Alias", "kind": "alternate", "language": "en"}],
    )
    registry = build_entity_registry([record])
    hostile = HostileEntities(registry["entities"])
    matches = alias_candidates(
        hostile,
        HostileString("Synthetic Alias"),
        entity_type=HostileString("person"),
        namespace=HostileString("sfra"),
        language=HostileString("EN"),
    )

    assert len(matches) == 1
    assert matches[0]["record_id"] == record["record_id"]
    assert hostile.lookups
    assert all(type(key) is str for key in hostile.lookups)


def test_alias_candidates_rejects_entity_mapping_over_count_after_bounded_snapshot(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.entity_registry as entity_module

    monkeypatch.setattr(entity_module, "_MAX_ENTITIES", 1)
    first = _entity_record("sfra", "person", "fixture/person/alias-limit-1", "First")
    second = _entity_record("sfra", "person", "fixture/person/alias-limit-2", "Second")

    class UnderreportedEntities(Mapping):
        def __iter__(self):
            yield first["body"]["entity"]["entity_id"]
            yield second["body"]["entity"]["entity_id"]

        def __len__(self) -> int:
            return 0

        def __getitem__(self, key):
            if key == first["body"]["entity"]["entity_id"]:
                return first
            if key == second["body"]["entity"]["entity_id"]:
                return second
            raise KeyError(key)

    with pytest.raises(
        EntityRegistryValidationError,
        match="entity count limit",
    ):
        entity_module.alias_candidates(
            UnderreportedEntities(),
            "First",
        )


def test_alias_candidates_applies_item_budget_per_entity_record(monkeypatch) -> None:
    from sfra_memory.entity_registry import alias_candidates, build_entity_registry
    import sfra_memory.entity_registry as entity_module

    first_aliases = [
        {"value": f"First Alias {index}", "kind": "alternate", "language": "en"}
        for index in range(30)
    ]
    second_aliases = [
        {"value": f"Second Alias {index}", "kind": "alternate", "language": "en"}
        for index in range(30)
    ]
    first = _entity_record(
        "sfra",
        "person",
        "fixture/person/alias-budget-1",
        "First Person",
        first_aliases,
    )
    second = _entity_record(
        "sfra",
        "person",
        "fixture/person/alias-budget-2",
        "Second Person",
        second_aliases,
    )
    registry = build_entity_registry([first, second])
    monkeypatch.setattr(entity_module, "_MAX_REGISTRY_JSON_ITEMS", 200)

    matches = alias_candidates(registry["entities"], "First Alias 7")
    assert len(matches) == 1
    assert matches[0]["record_id"] == first["record_id"]



def test_alias_candidates_rejects_builtin_entity_map_mutated_by_record_callback() -> None:
    from collections.abc import Mapping
    from sfra_memory.entity_registry import alias_candidates

    first = _entity_record(
        "sfra",
        "person",
        "fixture/person/alias-map-torn-first",
        "First Person",
    )
    second = _entity_record(
        "sfra",
        "person",
        "fixture/person/alias-map-torn-second",
        "Second Person",
    )
    second_id = second["body"]["entity"]["entity_id"]
    entities = {
        first["body"]["entity"]["entity_id"]: first,
        second_id: second,
    }
    replacement = dict(second)

    class Mutator(Mapping):
        def __iter__(self):
            yield "trigger"

        def __len__(self):
            return 1

        def __getitem__(self, key):
            entities[second_id] = replacement
            return "captured"

    # Compute the content-addressed ID for the normalized JSON value first,
    # then replace its container with a Mapping that snapshots to that value.
    first["body"]["metadata"] = {"trigger": "captured"}
    first["record_id"] = logical_record_id(first, "record_id")
    first["body"]["metadata"] = Mutator()

    with pytest.raises(
        EntityRegistryValidationError,
        match="mapping changed during normalization",
    ):
        alias_candidates(entities, "First Person")

def test_registry_json_snapshot_rejects_oversized_string_before_builtin_copy() -> None:
    import tracemalloc
    from collections.abc import Mapping
    from sfra_memory.entity_registry import _snapshot_registry_json_value

    class HostileText(str):
        def __len__(self):
            raise AssertionError("caller-defined string length must not run")

        def __iter__(self):
            raise AssertionError("caller-defined string iteration must not run")

    # The caller-owned object is created before tracing. Only validation-time
    # allocations are measured.
    oversized = HostileText("x" * 4_000_000)

    class OversizedKeyMapping(Mapping):
        def __init__(self) -> None:
            self.lookups = 0

        def __iter__(self):
            yield oversized

        def __len__(self):
            raise AssertionError("caller-defined Mapping length must not run")

        def __getitem__(self, key):
            self.lookups += 1
            raise AssertionError("oversized key must be rejected before lookup")

    def peak_delta(call) -> int:
        was_tracing = tracemalloc.is_tracing()
        if not was_tracing:
            tracemalloc.start()
        else:
            tracemalloc.reset_peak()
        baseline, _ = tracemalloc.get_traced_memory()
        try:
            with pytest.raises(
                EntityRegistryValidationError,
                match="canonical JSON byte limit",
            ):
                call()
            _current, peak = tracemalloc.get_traced_memory()
            return max(0, peak - baseline)
        finally:
            if not was_tracing:
                tracemalloc.stop()

    supplied_mapping = OversizedKeyMapping()
    key_peak = peak_delta(
        lambda: _snapshot_registry_json_value(
            supplied_mapping,
            label="oversized key",
            maximum_bytes=1024,
        )
    )
    assert key_peak < 1_000_000
    assert supplied_mapping.lookups == 0

    value_peak = peak_delta(
        lambda: _snapshot_registry_json_value(
            {"value": oversized},
            label="oversized value",
            maximum_bytes=1024,
        )
    )
    assert value_peak < 1_000_000

def test_registry_json_snapshot_rejects_oversized_integer_before_copy() -> None:
    import tracemalloc
    from sfra_memory.entity_registry import _snapshot_registry_json_value

    class HostileInt(int):
        def __int__(self):
            raise AssertionError("caller-defined integer conversion must not run")

    # About 1 MiB of caller-owned integer storage is allocated before tracing.
    oversized = HostileInt(1 << 8_000_000)

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(
            EntityRegistryValidationError,
            match="canonical JSON byte limit",
        ):
            _snapshot_registry_json_value(
                {"value": oversized},
                label="oversized integer",
                maximum_bytes=1024,
            )
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()

def test_registry_json_snapshot_rejects_nested_builtin_mutation_from_later_mapping() -> None:
    from collections.abc import Mapping
    from sfra_memory.entity_registry import _snapshot_registry_json_value

    nested = {"state": "original"}

    class MutatingMapping(Mapping):
        def __len__(self):
            return 1

        def __iter__(self):
            yield "trigger"

        def __getitem__(self, key):
            assert type(key) is str
            nested["state"] = "changed"
            return "captured"

    supplied = {
        "a_nested": nested,
        "z_later_callback": MutatingMapping(),
    }
    with pytest.raises(
        EntityRegistryValidationError,
        match="mapping changed during normalization",
    ):
        _snapshot_registry_json_value(
            supplied,
            label="nested record snapshot",
        )

def test_registry_json_snapshot_bounds_revalidation_after_callback_growth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tracemalloc
    from collections.abc import Mapping
    import sfra_memory.entity_registry as entity_module

    monkeypatch.setattr(entity_module, "_MAX_REGISTRY_JSON_ITEMS", 128)
    earlier: dict[str, object] = {"already_read": "before"}

    class Mutator(Mapping):
        baseline = 0

        def __len__(self):
            return 1

        def __iter__(self):
            yield "trigger"

        def __getitem__(self, key):
            assert type(key) is str
            earlier.update({f"extra-{index}": "value" for index in range(4096)})
            tracemalloc.reset_peak()
            self.baseline = tracemalloc.get_traced_memory()[0]
            return "captured"

    mutator = Mutator()
    supplied = {
        "a_previously_copied": earlier,
        "z_later_callback": mutator,
    }
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        with pytest.raises(
            EntityRegistryValidationError,
            match="mapping changed during normalization",
        ):
            entity_module._snapshot_registry_json_value(
                supplied,
                label="record graph growth",
            )
        _current, peak = tracemalloc.get_traced_memory()
        assert peak - mutator.baseline < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()

@pytest.mark.parametrize("container_kind", ["mapping", "list"])
def test_registry_record_sequence_preflights_later_builtin_graph_before_first_mapping_callback(
    container_kind: str,
) -> None:
    from collections.abc import Mapping
    from sfra_memory.entity_registry import _snapshot_registry_record_sequence

    if container_kind == "mapping":
        nested: object = {"state": "original"}

        class Mutator(Mapping):
            def __iter__(self):
                yield "trigger"

            def __len__(self) -> int:
                return 1

            def __getitem__(self, key):
                nested["state"] = "mutated"
                return "captured"

        expected_message = "mapping changed during normalization"
    else:
        nested_list: list[object] = ["original"]

        class Mutator(Mapping):
            def __iter__(self):
                yield "trigger"

            def __len__(self) -> int:
                return 1

            def __getitem__(self, key):
                nested_list[0] = "mutated"
                return "captured"

        nested = nested_list
        expected_message = "array changed during normalization"

    records = [
        {"a_callback": Mutator()},
        {"z_nested": nested},
    ]
    with pytest.raises(EntityRegistryValidationError, match=expected_message):
        _snapshot_registry_record_sequence(
            records,
            label="synthetic cross-record graph preflight",
        )


def test_relation_qualifier_mapping_rejects_oversized_integer_before_copy() -> None:
    import tracemalloc

    class HostileInteger(int):
        def __int__(self):
            raise AssertionError("caller-defined integer conversion must not run")

    # Allocate the caller-owned input before tracing; only validation-time
    # allocations are measured.
    oversized = HostileInteger(1 << 32_000_000)
    qualifiers = {"numeric": oversized}

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(
            EntityRegistryValidationError,
            match="relation qualifier integer is outside the allowed bounds",
        ):
            relation_id_for(
                "member_of",
                "ent:" + "a" * 64,
                "ent:" + "b" * 64,
                qualifiers,
            )
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()


def test_registry_json_snapshot_preflights_exact_utf8_bytes_before_string_copy() -> None:
    import tracemalloc
    from collections.abc import Mapping
    from sfra_memory.entity_registry import _snapshot_registry_json_value

    class HostileUnicode(str):
        def __len__(self):
            raise AssertionError("caller-defined string length must not run")

        def __iter__(self):
            raise AssertionError("caller-defined string iteration must not run")

    # 300,000 Euro signs occupy 900 KB as UTF-8 but only 300,000 codepoints.
    # This passes a character-count preflight and must be rejected by the
    # exact UTF-8 counter before str.__str__ allocates a normalized copy.
    oversized = HostileUnicode("€" * 300_000)

    class OversizedKeyMapping(Mapping):
        def __iter__(self):
            yield oversized

        def __len__(self):
            raise AssertionError("caller Mapping length override must not run")

        def __getitem__(self, key):
            raise AssertionError("oversized key must be rejected before lookup")

    def peak_delta(call) -> int:
        was_tracing = tracemalloc.is_tracing()
        if not was_tracing:
            tracemalloc.start()
        else:
            tracemalloc.reset_peak()
        baseline, _ = tracemalloc.get_traced_memory()
        try:
            with pytest.raises(
                EntityRegistryValidationError,
                match="canonical JSON byte limit",
            ):
                call()
            _current, peak = tracemalloc.get_traced_memory()
            return max(0, peak - baseline)
        finally:
            if not was_tracing:
                tracemalloc.stop()

    key_peak = peak_delta(
        lambda: _snapshot_registry_json_value(
            OversizedKeyMapping(),
            label="oversized UTF-8 key",
            maximum_bytes=512 * 1024,
        )
    )
    assert key_peak < 1_000_000

    value_peak = peak_delta(
        lambda: _snapshot_registry_json_value(
            {"value": oversized},
            label="oversized UTF-8 value",
            maximum_bytes=512 * 1024,
        )
    )
    assert value_peak < 1_000_000

def test_registry_record_sequence_aggregate_item_budget_counts_repeated_builtin_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.entity_registry as registry_module

    monkeypatch.setattr(registry_module, "_MAX_REGISTRY_INPUT_ITEMS", 5)
    shared_record = {"body": {"value": "synthetic"}}

    # The same builtin object graph appears twice. Preflight guard storage may
    # deduplicate identity snapshots, but the normalized JSON contains two
    # occurrences and must charge both against the aggregate item ceiling.
    with pytest.raises(
        EntityRegistryValidationError,
        match="aggregate JSON item-count limit",
    ):
        registry_module._snapshot_registry_record_sequence(
            [shared_record, shared_record],
            label="synthetic repeated graph aggregate budget",
        )


def test_registry_record_sequence_preflights_first_record_graph_before_later_callback() -> None:
    from collections.abc import Mapping
    import sfra_memory.entity_registry as entity_module

    nested = {"state": "original"}

    class MutatingLaterRecord(Mapping):
        def __len__(self) -> int:
            return 1

        def __iter__(self):
            yield "trigger"

        def __getitem__(self, key):
            nested["state"] = "changed"
            return "captured"

    records = [
        {"nested": nested},
        MutatingLaterRecord(),
    ]

    with pytest.raises(
        EntityRegistryValidationError,
        match="mapping changed during normalization",
    ):
        entity_module._snapshot_registry_record_sequence(
            records,
            label="synthetic nested registry sequence",
        )


def test_registry_custom_sequence_preflights_each_builtin_graph_before_next_yield() -> None:
    from collections.abc import Sequence
    import sfra_memory.entity_registry as entity_module

    nested = {"state": "original"}
    first = {"nested": nested}
    second = {"record_kind": "claim"}

    class MutatingSequence(Sequence):
        def __len__(self) -> int:
            return 2

        def __getitem__(self, index: int):
            if index == 0:
                return first
            if index == 1:
                # The sequence's own iterator mutates the first yielded record
                # before the full sequence has been enumerated.
                nested["state"] = "changed"
                return second
            raise IndexError

    with pytest.raises(
        EntityRegistryValidationError,
        match="mapping changed during normalization",
    ):
        entity_module._snapshot_registry_record_sequence(
            MutatingSequence(),
            label="synthetic custom sequence graph",
        )




def test_registry_sequence_snapshot_revalidation_bounds_late_dict_growth_work() -> None:
    import tracemalloc
    from collections.abc import Mapping
    import sfra_memory.entity_registry as registry_module

    earlier: dict[str, object] = {"value": "before"}
    verification_baseline: int | None = None

    class Mutator(Mapping):
        def __iter__(self):
            yield "trigger"

        def __len__(self):
            return 1

        def __getitem__(self, key):
            nonlocal verification_baseline
            # This mutation is caller-owned input preparation. Reset the peak
            # after it so the measurement covers only snapshot revalidation.
            earlier.update(
                {f"extra-{index}": "value" for index in range(30_000)}
            )
            tracemalloc.reset_peak()
            verification_baseline, _ = tracemalloc.get_traced_memory()
            return "mutation completed"

    records = [
        {"nested": earlier},
        Mutator(),
    ]
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        with pytest.raises(
            EntityRegistryValidationError,
            match="mapping changed during normalization",
        ):
            registry_module._snapshot_registry_record_sequence(
                records,
                label="bounded revalidation allocation regression",
            )
        assert verification_baseline is not None
        _current, peak = tracemalloc.get_traced_memory()
        assert peak - verification_baseline < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()
