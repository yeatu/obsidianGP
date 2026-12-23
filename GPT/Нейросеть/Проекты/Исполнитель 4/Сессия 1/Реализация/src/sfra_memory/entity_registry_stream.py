"""Bounded Entity Registry metadata accumulator shared by V1 and V2 audits.

Only the identity/revision/link metadata needed to validate the registry is
retained. Descriptive knowledge text and complete record objects are discarded
after their per-record validators have run. The same bounded collector is used
by the authoritative V1 MemoryAuditor and the candidate V2 EventLedger audit.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping

from .entity_registry import (
    _MAX_ENTITIES,
    _MAX_RELATIONS,
    EntityRegistryValidationError,
    _snapshot_registry_record,
    validate_entity_record,
    validate_relation_record,
)


class EntityRegistryStreamAuditError(ValueError):
    """A streamed Entity Registry has invalid identity or revision lineage."""


@dataclass(frozen=True)
class _RevisionRef:
    stable_id: str
    record_id: str
    supersedes: str | None
    position: int


@dataclass(frozen=True)
class _RelationRef:
    stable_id: str
    record_id: str
    supersedes: str | None
    source_entity_id: str
    target_entity_id: str
    position: int


def _validate_facet_assignment_registry_target(
    target: Any,
    audit: "EntityRegistryStreamAudit",
) -> None:
    """Require typed Entity/Relation assignment targets to exist earlier in the stream.

    Only builtin dictionaries and exact builtin string keys/values are accepted
    at this trust boundary. Non-Registry target types remain governed by their
    event-time taxonomy and are not looked up in the Entity Registry.
    """
    if type(target) is not dict:
        raise EntityRegistryStreamAuditError("facet-assignment target must be a builtin object")

    target_values: dict[str, Any] = {}
    seen: set[str] = set()
    for key, value in dict.items(target):
        if not isinstance(key, str):
            continue
        if str.__eq__(key, "target_type") is True or str.__eq__(key, "target_id") is True:
            if type(key) is not str:
                raise EntityRegistryStreamAuditError("facet-assignment target keys must be builtin strings")
            if key in seen:
                raise EntityRegistryStreamAuditError("facet-assignment target contains duplicate identity keys")
            seen.add(key)
            target_values[key] = value

    target_type = target_values.get("target_type")
    target_id = target_values.get("target_id")
    if type(target_type) is not str or type(target_id) is not str or not target_id:
        raise EntityRegistryStreamAuditError("facet-assignment target identity is malformed")
    if target_type == "entity" and not audit.contains_entity(target_id):
        raise EntityRegistryStreamAuditError("entity target is missing from prior Entity Registry events")
    if target_type == "relation" and not audit.contains_relation(target_id):
        raise EntityRegistryStreamAuditError("relation target is missing from prior Entity Registry events")


class EntityRegistryStreamAudit:
    """Collect bounded identity descriptors and validate final registry lineage.

    The limits deliberately match the authoritative v1 Entity Registry:
    at most 1,000 entity revisions and 5,000 relation revisions. The collector
    stores no full Knowledge records or descriptive text.
    """

    def __init__(self) -> None:
        self._entities: list[_RevisionRef] = []
        self._relations: list[_RelationRef] = []
        self._entity_ids: set[str] = set()
        self._relation_ids: set[str] = set()
        self._entity_revision_digests: set[tuple[str, str]] = set()
        self._relation_revision_digests: set[tuple[str, str]] = set()
        # One shared position preserves EventLedger order across entity and relation records.
        self._next_position = 0
        self._validated = False

    @property
    def entity_revision_count(self) -> int:
        return len(self._entities)

    @property
    def relation_revision_count(self) -> int:
        return len(self._relations)

    def add_knowledge_record(
        self,
        record: Mapping[str, Any],
        *,
        object_sha256: str | None = None,
    ) -> None:
        """Validate Registry metadata and optionally retain its immutable object digest."""
        if object_sha256 is not None and (
            type(object_sha256) is not str
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", object_sha256)
        ):
            raise EntityRegistryStreamAuditError("Entity Registry object digest is malformed")
        if self._validated:
            raise EntityRegistryStreamAuditError(
                "cannot append Entity Registry records after final validation"
            )
        if isinstance(record, dict):
            # Parsed V1 EventLedger records are builtin dictionaries. Keep the
            # unrelated-Knowledge fast-skip without invoking caller overrides.
            record_kind_hint = None
            record_kind_key_count = 0
            unsafe_record_kind_key = False
            try:
                # A base dict lookup can still invoke equality hooks on a
                # stored str-subclass key. Walk builtin storage and compare
                # through str.__eq__ instead. The fast skip is safe only when
                # exactly one exact builtin str key names record_kind: a
                # str-subclass key with a different hash can coexist beside
                # the canonical key and normalize to a duplicate later.
                for key, value in dict.items(record):
                    if isinstance(key, str) and str.__eq__(key, "record_kind") is True:
                        record_kind_key_count += 1
                        if type(key) is not str or record_kind_key_count > 1:
                            unsafe_record_kind_key = True
                        else:
                            record_kind_hint = value
            except Exception:
                raise EntityRegistryStreamAuditError(
                    "knowledge record kind could not be read safely"
                ) from None
            if not unsafe_record_kind_key:
                if not isinstance(record_kind_hint, str):
                    return
                record_kind_hint = str.__str__(record_kind_hint)
                if record_kind_hint not in {"entity", "relation"}:
                    return
        elif not isinstance(record, Mapping):
            raise EntityRegistryStreamAuditError(
                "knowledge record kind could not be read safely"
            )

        try:
            # Custom Mappings are snapshotted before dispatch; builtin registry
            # records are snapshotted before retaining metadata. The normalized
            # builtin record_kind is the only authority used below.
            record, _ = _snapshot_registry_record(
                record,
                label="Entity Registry stream knowledge record",
            )
        except EntityRegistryValidationError as exc:
            raise EntityRegistryStreamAuditError(
                f"Entity Registry stream record is invalid: {exc}"
            ) from exc
        record_kind_hint = record.get("record_kind")
        if not isinstance(record_kind_hint, str):
            return
        record_kind_hint = str.__str__(record_kind_hint)
        if record_kind_hint not in {"entity", "relation"}:
            return

        if record_kind_hint == "entity":
            if len(self._entities) >= _MAX_ENTITIES:
                raise EntityRegistryStreamAuditError(
                    "Entity Registry entity revision count exceeds the v1 bound"
                )
            try:
                descriptor = validate_entity_record(record)
            except EntityRegistryValidationError as exc:
                raise EntityRegistryStreamAuditError(
                    f"entity identity record is invalid: {exc}"
                ) from exc
            stable_id = str(descriptor["entity_id"])
            self._entities.append(
                _RevisionRef(
                    stable_id=stable_id,
                    record_id=str(record["record_id"]),
                    supersedes=record.get("supersedes"),
                    position=self._next_position,
                )
            )
            self._entity_ids.add(stable_id)
            if object_sha256 is not None:
                self._entity_revision_digests.add((stable_id, object_sha256))
            self._next_position += 1
        elif record_kind_hint == "relation":
            if len(self._relations) >= _MAX_RELATIONS:
                raise EntityRegistryStreamAuditError(
                    "Entity Registry relation revision count exceeds the v1 bound"
                )
            try:
                descriptor = validate_relation_record(record)
            except EntityRegistryValidationError as exc:
                raise EntityRegistryStreamAuditError(
                    f"relation identity record is invalid: {exc}"
                ) from exc
            stable_id = str(descriptor["relation_id"])
            self._relations.append(
                _RelationRef(
                    stable_id=stable_id,
                    record_id=str(record["record_id"]),
                    supersedes=record.get("supersedes"),
                    source_entity_id=str(descriptor["source_entity_id"]),
                    target_entity_id=str(descriptor["target_entity_id"]),
                    position=self._next_position,
                )
            )
            self._relation_ids.add(stable_id)
            if object_sha256 is not None:
                self._relation_revision_digests.add((stable_id, object_sha256))
            self._next_position += 1

    def contains_entity(self, entity_id: str) -> bool:
        """Return whether a builtin stable Entity ID appeared earlier in the event stream."""
        return type(entity_id) is str and entity_id in self._entity_ids

    def contains_relation(self, relation_id: str) -> bool:
        """Return whether a builtin stable Relation ID appeared earlier in the event stream."""
        return type(relation_id) is str and relation_id in self._relation_ids

    def contains_target_revision(
        self,
        target_type: str,
        target_id: str,
        content_hash: str,
    ) -> bool:
        """Check exact content-addressed membership in a typed Registry revision chain."""
        if (
            type(target_type) is not str
            or type(target_id) is not str
            or not target_id
            or type(content_hash) is not str
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", content_hash)
        ):
            return False
        if target_type == "entity":
            return (target_id, content_hash) in self._entity_revision_digests
        if target_type == "relation":
            return (target_id, content_hash) in self._relation_revision_digests
        return False

    @staticmethod
    def _latest_revisions(
        entries: list[_RevisionRef] | list[_RelationRef],
        *,
        label: str,
    ) -> dict[str, _RevisionRef | _RelationRef]:
        """Validate one-root, no-fork, fully connected revision chains."""
        groups: dict[str, dict[str, _RevisionRef | _RelationRef]] = {}
        for entry in entries:
            group = groups.setdefault(entry.stable_id, {})
            if entry.record_id in group:
                raise EntityRegistryStreamAuditError(
                    f"{label} revision record IDs are duplicated"
                )
            group[entry.record_id] = entry

        latest: dict[str, _RevisionRef | _RelationRef] = {}
        for stable_id, by_record_id in groups.items():
            child_by_parent: dict[str, _RevisionRef | _RelationRef] = {}
            roots: list[_RevisionRef | _RelationRef] = []
            for entry in by_record_id.values():
                predecessor = entry.supersedes
                if predecessor is None:
                    roots.append(entry)
                    continue
                predecessor_entry = by_record_id.get(predecessor)
                if predecessor_entry is None:
                    raise EntityRegistryStreamAuditError(
                        f"{label} revision predecessor is missing"
                    )
                if predecessor_entry.position >= entry.position:
                    raise EntityRegistryStreamAuditError(
                        f"{label} revision predecessor must appear earlier in the EventLedger"
                    )
                if predecessor in child_by_parent:
                    raise EntityRegistryStreamAuditError(
                        f"{label} revision history contains a fork"
                    )
                child_by_parent[predecessor] = entry

            if len(roots) != 1:
                raise EntityRegistryStreamAuditError(
                    f"{label} revision history must have exactly one root"
                )

            current = roots[0]
            visited = {current.record_id}
            while current.record_id in child_by_parent:
                current = child_by_parent[current.record_id]
                if current.record_id in visited:
                    raise EntityRegistryStreamAuditError(
                        f"{label} revision history contains a cycle"
                    )
                visited.add(current.record_id)

            if len(visited) != len(by_record_id):
                raise EntityRegistryStreamAuditError(
                    f"{label} revision history is disconnected or cyclic"
                )
            latest[stable_id] = current

        return latest

    def validate(self) -> dict[str, int]:
        """Validate revision graphs and relation endpoints; return bounded counts."""
        if self._validated:
            raise EntityRegistryStreamAuditError(
                "Entity Registry stream audit was already finalized"
            )
        self._validated = True
        latest_entities = self._latest_revisions(
            self._entities,
            label="entity",
        )
        latest_relations = self._latest_revisions(
            self._relations,
            label="relation",
        )
        first_entity_positions: dict[str, int] = {}
        for entity in self._entities:
            first_entity_positions.setdefault(entity.stable_id, entity.position)
        # Every relation revision must reference entities that already existed
        # at that point in the append-only EventLedger, not merely in its final state.
        for relation in self._relations:
            assert isinstance(relation, _RelationRef)
            for endpoint in (relation.source_entity_id, relation.target_entity_id):
                entity_position = first_entity_positions.get(endpoint)
                if entity_position is None:
                    raise EntityRegistryStreamAuditError(
                        "relation references an entity missing from this memory snapshot"
                    )
                if entity_position >= relation.position:
                    raise EntityRegistryStreamAuditError(
                        "relation endpoint must appear earlier in the EventLedger"
                    )
        return {
            "entity_revision_count": len(self._entities),
            "entity_count": len(latest_entities),
            "relation_revision_count": len(self._relations),
            "relation_count": len(latest_relations),
        }
