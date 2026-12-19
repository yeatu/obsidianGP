"""Stable entity identity, append-only revisions and non-recursive relation links.

Entity IDs are derived only from an explicit identity tuple. They are not object
hashes and never contain a pointer to an entity record. Relations refer to these
stable IDs rather than record/object digests, so content-addressed objects cannot
form reference cycles even when the semantic relation graph itself is cyclic.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from .canonical import canonical_json_bytes, content_digest, logical_record_id

_ENTITY_ID_RE = re.compile(r"^ent:[0-9a-f]{64}$")
_RELATION_ID_RE = re.compile(r"^rel:[0-9a-f]{64}$")
_RECORD_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_ALIAS_KIND = frozenset({
    "alternate",
    "former",
    "acronym",
    "transliteration",
    "short",
    "external_id",
})
_RELATION_TYPES = frozenset({
    "part_of",
    "instance_of",
    "causes",
    "caused_by",
    "precedes",
    "follows",
    "located_in",
    "member_of",
    "owns",
    "uses",
    "opposes",
    "supports",
    "contradicts",
    "alias_of",
    "derived_from",
})
_MAX_ENTITIES = 1000
_MAX_RELATIONS = 5000
_MAX_ALIASES = 100
_MAX_QUALIFIERS = 32


class EntityRegistryValidationError(ValueError):
    """An entity identity, revision chain or relation link is invalid."""


def _required_text(value: Any, label: str, *, max_length: int = 512) -> str:
    if isinstance(value, str):
        # Check the underlying string size before making an exact builtin copy.
        # A caller can supply a very large str subclass; copying it first would
        # allocate the full payload before the bounded-text rejection.
        if str.__len__(value) > max_length:
            raise EntityRegistryValidationError(f"{label} must be a bounded, trimmed string")
        value = str.__str__(value)
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or len(value) > max_length
        or any(ord(char) < 32 for char in value)
    ):
        raise EntityRegistryValidationError(f"{label} must be a bounded, trimmed string")
    return value


def normalize_alias(value: str) -> str:
    """Normalize bounded display aliases for lookup only; never use this as entity identity."""
    if not isinstance(value, str):
        raise EntityRegistryValidationError("alias value must be a string")
    if str.__len__(value) > 512:
        raise EntityRegistryValidationError("alias value must be a bounded string")
    value = str.__str__(value)
    normalized = unicodedata.normalize("NFKC", value)
    return " ".join(normalized.split()).casefold()


def _identity_descriptor(namespace: str, entity_type: str, identity_key: str) -> dict[str, str]:
    namespace = _required_text(namespace, "entity namespace", max_length=128)
    entity_type = _required_text(entity_type, "entity type", max_length=64)
    identity_key = _required_text(identity_key, "entity identity key", max_length=512)
    if not _SLUG_RE.fullmatch(namespace) or not _SLUG_RE.fullmatch(entity_type):
        raise EntityRegistryValidationError("entity namespace and type must use stable lowercase slugs")
    # Identity keys are opaque and case-sensitive. NFC removes equivalent Unicode
    # encodings without changing the case semantics of external identifiers.
    identity_key = unicodedata.normalize("NFC", identity_key)
    return {
        "namespace": namespace,
        "entity_type": entity_type,
        "identity_key": identity_key,
    }


def entity_id_for(namespace: str, entity_type: str, identity_key: str) -> str:
    """Return a stable opaque entity ID from an explicit, immutable identity key."""
    descriptor = {
        "format": "sfra.entity-identity.v1",
        **_identity_descriptor(namespace, entity_type, identity_key),
    }
    digest = content_digest(canonical_json_bytes(descriptor))
    return "ent:" + digest.split(":", 1)[1]


def _validate_aliases(value: Any, preferred_label: str) -> list[dict[str, str]]:
    if not isinstance(value, list) or len(value) > _MAX_ALIASES:
        raise EntityRegistryValidationError("entity aliases must be a bounded array")
    keys: set[tuple[str, str, str]] = set()
    result: list[dict[str, str]] = []
    preferred_key = normalize_alias(preferred_label)
    for alias in value:
        if not isinstance(alias, Mapping):
            raise EntityRegistryValidationError("entity alias must be an object")
        if set(alias) - {"value", "language", "kind", "scope"}:
            raise EntityRegistryValidationError("entity alias contains unsupported fields")
        label = _required_text(alias.get("value"), "entity alias", max_length=512)
        kind = alias.get("kind", "alternate")
        if kind not in _ALIAS_KIND:
            raise EntityRegistryValidationError("entity alias kind is unsupported")
        language = alias.get("language", "")
        scope = alias.get("scope", "")
        if language:
            language = _required_text(language, "alias language", max_length=35)
            if not re.fullmatch(r"[A-Za-z0-9-]+", language):
                raise EntityRegistryValidationError("alias language tag is malformed")
            language = language.lower()
        if scope:
            scope = _required_text(scope, "alias scope", max_length=256)
        key = (normalize_alias(label), language, normalize_alias(scope) if scope else "")
        if not key[0] or key[0] == preferred_key or key in keys:
            raise EntityRegistryValidationError("entity aliases must be non-empty and unique")
        keys.add(key)
        projected = {"value": label, "kind": kind}
        if language:
            projected["language"] = language
        if scope:
            projected["scope"] = scope
        result.append(projected)
    return result


def validate_entity_record(record: Mapping[str, Any]) -> Mapping[str, Any]:
    """Validate an immutable knowledge record carrying a stable entity identity."""
    if record.get("format") != "sfra.knowledge-record.v1" or record.get("record_kind") != "entity":
        raise EntityRegistryValidationError("entity record format or kind is invalid")
    record_id = record.get("record_id")
    if not isinstance(record_id, str) or not _RECORD_ID_RE.fullmatch(record_id):
        raise EntityRegistryValidationError("entity record logical ID is invalid")
    if record_id != logical_record_id(record, "record_id"):
        raise EntityRegistryValidationError("entity record logical ID does not match its content")
    body = record.get("body")
    if not isinstance(body, Mapping):
        raise EntityRegistryValidationError("entity record body is invalid")
    entity = body.get("entity")
    if not isinstance(entity, Mapping):
        raise EntityRegistryValidationError("entity identity descriptor is missing")
    if set(entity) != {
        "entity_id", "namespace", "entity_type", "identity_key", "preferred_label", "aliases"
    }:
        raise EntityRegistryValidationError("entity identity descriptor fields are incomplete or unsupported")

    identity = _identity_descriptor(
        entity.get("namespace"),
        entity.get("entity_type"),
        entity.get("identity_key"),
    )
    entity_id = entity.get("entity_id")
    expected_id = entity_id_for(**identity)
    if not isinstance(entity_id, str) or not _ENTITY_ID_RE.fullmatch(entity_id) or entity_id != expected_id:
        raise EntityRegistryValidationError("stable entity ID does not match its identity tuple")
    preferred_label = _required_text(entity.get("preferred_label"), "preferred label")
    if body.get("label") != preferred_label:
        raise EntityRegistryValidationError("knowledge label must match the entity preferred label")
    if not isinstance(body.get("content"), str):
        raise EntityRegistryValidationError("entity descriptive content must be a string")
    _validate_aliases(entity.get("aliases"), preferred_label)
    supersedes = record.get("supersedes")
    if supersedes is not None and (
        not isinstance(supersedes, str) or not _RECORD_ID_RE.fullmatch(supersedes)
    ):
        raise EntityRegistryValidationError("entity revision predecessor is invalid")
    return entity


def _snapshot_relation_qualifiers(value: Mapping[str, Any]) -> dict[str, Any]:
    """Copy bounded qualifier keys/values without trusting Mapping size or key methods."""
    if not isinstance(value, Mapping):
        raise EntityRegistryValidationError("relation qualifiers must be a bounded object")
    copied: dict[str, Any] = {}
    try:
        if isinstance(value, dict):
            iterator = iter(dict.items(value))
            is_builtin_dict = True
        else:
            iterator = iter(value)
            is_builtin_dict = False
        for entry in iterator:
            if len(copied) >= _MAX_QUALIFIERS:
                raise EntityRegistryValidationError(
                    "relation qualifiers must be a bounded object"
                )
            if is_builtin_dict:
                key, item_value = entry
            else:
                key, item_value = entry, None
            if not isinstance(key, str):
                raise EntityRegistryValidationError(
                    "relation qualifier keys must be bounded strings"
                )
            canonical_key = _required_text(
                key,
                "relation qualifier key",
                max_length=64,
            )
            if canonical_key in copied:
                raise EntityRegistryValidationError(
                    "relation qualifier keys must be unique after normalization"
                )
            if not is_builtin_dict:
                # The custom Mapping sees only the normalized builtin key.
                item_value = value[canonical_key]
            if isinstance(item_value, str):
                # Relation qualifier strings are limited to 512 characters.
                # Reject oversized subclasses before allocating a builtin copy.
                if str.__len__(item_value) > 512:
                    raise EntityRegistryValidationError(
                        "relation qualifier text is outside the allowed bounds"
                    )
                item_value = str.__str__(item_value)
            elif isinstance(item_value, int) and type(item_value) is not bool:
                item_value = int.__int__(item_value)
            elif isinstance(item_value, float):
                item_value = float.__float__(item_value)
            copied[canonical_key] = item_value
    except EntityRegistryValidationError:
        raise
    except Exception:
        raise EntityRegistryValidationError(
            "relation qualifiers could not be enumerated safely"
        ) from None
    return copied


def _relation_descriptor(
    relation_type: str,
    source_entity_id: str,
    target_entity_id: str,
    qualifiers: Mapping[str, Any],
) -> dict[str, Any]:
    relation_type = _required_text(relation_type, "relation type", max_length=64)
    if relation_type not in _RELATION_TYPES:
        raise EntityRegistryValidationError("relation type is not in the supported vocabulary")
    source_entity_id = _required_text(
        source_entity_id,
        "relation source entity ID",
        max_length=68,
    )
    target_entity_id = _required_text(
        target_entity_id,
        "relation target entity ID",
        max_length=68,
    )
    for entity_id in (source_entity_id, target_entity_id):
        if not _ENTITY_ID_RE.fullmatch(entity_id):
            raise EntityRegistryValidationError("relation endpoint is not a stable entity ID")
    if source_entity_id == target_entity_id:
        raise EntityRegistryValidationError("self-relations are not supported")
    if not isinstance(qualifiers, Mapping):
        raise EntityRegistryValidationError("relation qualifiers must be a bounded object")
    normalized_qualifiers = _snapshot_relation_qualifiers(qualifiers)
    for key, value in normalized_qualifiers.items():
        if not isinstance(value, (str, int, float, bool, type(None))) or isinstance(value, float) and not (value == value and abs(value) != float("inf")):
            raise EntityRegistryValidationError("relation qualifier values must be finite JSON scalars")
        if isinstance(value, str) and (len(value) > 512 or any(ord(char) < 32 for char in value)):
            raise EntityRegistryValidationError("relation qualifier text is outside the allowed bounds")
    return {
        "relation_type": relation_type,
        "source_entity_id": source_entity_id,
        "target_entity_id": target_entity_id,
        "qualifiers": normalized_qualifiers,
    }


def relation_id_for(
    relation_type: str,
    source_entity_id: str,
    target_entity_id: str,
    qualifiers: Mapping[str, Any] | None = None,
) -> str:
    """Return stable relation identity from predicate, endpoints and scalar qualifiers."""
    descriptor = {
        "format": "sfra.entity-relation-identity.v1",
        **_relation_descriptor(
            relation_type,
            source_entity_id,
            target_entity_id,
            {} if qualifiers is None else qualifiers,
        ),
    }
    digest = content_digest(canonical_json_bytes(descriptor))
    return "rel:" + digest.split(":", 1)[1]


def validate_relation_record(record: Mapping[str, Any]) -> Mapping[str, Any]:
    """Validate a relation record whose endpoints are stable IDs, not object hashes."""
    if record.get("format") != "sfra.knowledge-record.v1" or record.get("record_kind") != "relation":
        raise EntityRegistryValidationError("relation record format or kind is invalid")
    record_id = record.get("record_id")
    if not isinstance(record_id, str) or not _RECORD_ID_RE.fullmatch(record_id):
        raise EntityRegistryValidationError("relation record logical ID is invalid")
    if record_id != logical_record_id(record, "record_id"):
        raise EntityRegistryValidationError("relation record logical ID does not match its content")
    body = record.get("body")
    if not isinstance(body, Mapping):
        raise EntityRegistryValidationError("relation record body is invalid")
    relation = body.get("relation")
    if not isinstance(relation, Mapping) or set(relation) != {
        "relation_id", "relation_type", "source_entity_id", "target_entity_id", "qualifiers"
    }:
        raise EntityRegistryValidationError("relation descriptor fields are incomplete or unsupported")
    descriptor = _relation_descriptor(
        relation.get("relation_type"),
        relation.get("source_entity_id"),
        relation.get("target_entity_id"),
        relation.get("qualifiers"),
    )
    relation_id = relation.get("relation_id")
    expected_id = relation_id_for(**descriptor)
    if not isinstance(relation_id, str) or not _RELATION_ID_RE.fullmatch(relation_id) or relation_id != expected_id:
        raise EntityRegistryValidationError("stable relation ID does not match its relation tuple")
    if not isinstance(body.get("label"), str) or not isinstance(body.get("content"), str):
        raise EntityRegistryValidationError("relation label and content must be strings")
    supersedes = record.get("supersedes")
    if supersedes is not None and (
        not isinstance(supersedes, str) or not _RECORD_ID_RE.fullmatch(supersedes)
    ):
        raise EntityRegistryValidationError("relation revision predecessor is invalid")
    return relation


def _latest_revisions(
    records: Sequence[Mapping[str, Any]],
    *,
    stable_id: str,
    validate,
    label: str,
) -> dict[str, Mapping[str, Any]]:
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for record in records:
        descriptor = validate(record)
        key = descriptor.get(stable_id)
        groups[key].append(record)

    latest: dict[str, Mapping[str, Any]] = {}
    for stable_key, group in groups.items():
        by_record_id: dict[str, Mapping[str, Any]] = {}
        child_by_parent: dict[str, Mapping[str, Any]] = {}
        roots: list[Mapping[str, Any]] = []
        for record in group:
            record_id = record.get("record_id")
            if record_id in by_record_id:
                raise EntityRegistryValidationError(f"{label} revision record IDs are duplicated")
            by_record_id[record_id] = record
        for record in group:
            predecessor = record.get("supersedes")
            if predecessor is None:
                roots.append(record)
                continue
            if predecessor not in by_record_id:
                raise EntityRegistryValidationError(f"{label} revision predecessor is missing")
            if predecessor in child_by_parent:
                raise EntityRegistryValidationError(f"{label} revision history contains a fork")
            child_by_parent[predecessor] = record
        if len(roots) != 1:
            raise EntityRegistryValidationError(f"{label} revision history must have exactly one root")
        current = roots[0]
        visited = {current.get("record_id")}
        while current.get("record_id") in child_by_parent:
            current = child_by_parent[current.get("record_id")]
            record_id = current.get("record_id")
            if record_id in visited:
                raise EntityRegistryValidationError(f"{label} revision history contains a cycle")
            visited.add(record_id)
        if len(visited) != len(group):
            raise EntityRegistryValidationError(f"{label} revision history is disconnected")
        latest[stable_key] = current
    return latest


def validate_entity_revision(
    existing_records: Sequence[Mapping[str, Any]],
    incoming_record: Mapping[str, Any],
) -> None:
    """Require a new entity version to extend the exact current immutable revision."""
    entity = validate_entity_record(incoming_record)
    existing_entities = [item for item in existing_records if item.get("record_kind") == "entity"]
    latest = _latest_revisions(
        existing_entities,
        stable_id="entity_id",
        validate=validate_entity_record,
        label="entity",
    )
    current = latest.get(entity["entity_id"])
    if current is None:
        if incoming_record.get("supersedes") is not None:
            raise EntityRegistryValidationError("new entity identity cannot supersede another record")
        return
    if incoming_record.get("record_id") == current.get("record_id"):
        raise EntityRegistryValidationError("entity revision already exists; use the original event id for replay")
    if incoming_record.get("supersedes") != current.get("record_id"):
        raise EntityRegistryValidationError("entity update must supersede the exact current entity revision")


def validate_relation_revision(
    existing_records: Sequence[Mapping[str, Any]],
    incoming_record: Mapping[str, Any],
) -> None:
    """Require a new relation version to extend the exact current immutable revision."""
    relation = validate_relation_record(incoming_record)
    existing_relations = [item for item in existing_records if item.get("record_kind") == "relation"]
    latest = _latest_revisions(
        existing_relations,
        stable_id="relation_id",
        validate=validate_relation_record,
        label="relation",
    )
    current = latest.get(relation["relation_id"])
    if current is None:
        if incoming_record.get("supersedes") is not None:
            raise EntityRegistryValidationError("new relation identity cannot supersede another record")
        return
    if incoming_record.get("record_id") == current.get("record_id"):
        raise EntityRegistryValidationError("relation revision already exists; use the original event id for replay")
    if incoming_record.get("supersedes") != current.get("record_id"):
        raise EntityRegistryValidationError("relation update must supersede the exact current relation revision")


def build_entity_registry(
    records: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Mapping[str, Any]]]:
    """Validate entity/relation histories and resolve all relation endpoints.

    Returned maps contain the latest immutable record for each stable ID. Alias
    collisions are deliberately preserved; callers must report ambiguity rather
    than choosing an arbitrary entity.
    """
    entities = [item for item in records if item.get("record_kind") == "entity"]
    relations = [item for item in records if item.get("record_kind") == "relation"]
    if len(entities) > _MAX_ENTITIES or len(relations) > _MAX_RELATIONS:
        raise EntityRegistryValidationError("entity registry exceeds its bounded record count")
    latest_entities = _latest_revisions(
        entities,
        stable_id="entity_id",
        validate=validate_entity_record,
        label="entity",
    )
    latest_relations = _latest_revisions(
        relations,
        stable_id="relation_id",
        validate=validate_relation_record,
        label="relation",
    )
    for relation in latest_relations.values():
        descriptor = relation["body"]["relation"]
        if (
            descriptor["source_entity_id"] not in latest_entities
            or descriptor["target_entity_id"] not in latest_entities
        ):
            raise EntityRegistryValidationError("relation references an entity missing from this memory snapshot")
    return {"entities": latest_entities, "relations": latest_relations}


def alias_candidates(
    entities: Mapping[str, Mapping[str, Any]],
    query: str,
    *,
    entity_type: str | None = None,
    namespace: str | None = None,
    language: str | None = None,
    scope: str | None = None,
) -> list[Mapping[str, Any]]:
    """Return every entity matching a label/alias; never collapse ambiguous matches."""
    normalized_query = normalize_alias(query)
    if not normalized_query:
        raise EntityRegistryValidationError("entity lookup query is empty")
    selected: list[Mapping[str, Any]] = []
    for entity_id in sorted(entities):
        record = entities[entity_id]
        descriptor = record["body"]["entity"]
        if entity_type is not None and descriptor["entity_type"] != entity_type:
            continue
        if namespace is not None and descriptor["namespace"] != namespace:
            continue
        candidates = [(descriptor["preferred_label"], "", "")]
        for alias in descriptor["aliases"]:
            candidates.append((
                alias["value"],
                alias.get("language", ""),
                alias.get("scope", ""),
            ))
        matched = False
        for value, alias_language, alias_scope in candidates:
            if normalize_alias(value) != normalized_query:
                continue
            if language is not None and alias_language not in {"", language.lower()}:
                continue
            if scope is not None and alias_scope not in {"", scope}:
                continue
            matched = True
            break
        if matched:
            selected.append(record)
    return selected
