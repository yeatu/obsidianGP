from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    build_event_ledger_indexes,
    event_id_key,
    event_ledger_root_path,
    event_record_path,
)
from sfra_memory.facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FacetAssignmentLineageIndex,
    build_facet_assignment_lineage_head,
    cardinality_group_key_for_assignment,
    facet_assignment_lineage_node_path,
    facet_assignment_lineage_reference_path,
    facet_assignment_lineage_root_path,
)

TAXONOMY_SCHEMA_PATH = "memory/v1/schemas/facet-taxonomy.schema.json"

TAXONOMY_SCHEMA = {
    "type": "object",
    "required": [
        "format", "schema_version", "taxonomy_id", "version", "status",
        "created_at", "parent_taxonomy", "description", "facets", "review",
    ],
    "properties": {
        "format": {"const": "sfra.facet-taxonomy.v1"},
        "schema_version": {"const": 1},
        "taxonomy_id": {"type": "string", "minLength": 1},
        "version": {"type": "integer", "minimum": 1},
        "status": {"enum": ["draft", "review", "active", "retired"]},
        "created_at": {"type": "string", "format": "date-time"},
        "parent_taxonomy": {"type": ["object", "null"]},
        "description": {"type": "string"},
        "facets": {"type": "array", "items": {"type": "object"}},
        "review": {"type": ["object", "null"]},
    },
}


def install_reader_event_ledger(
    port: Any,
    taxonomy: Mapping[str, Any],
    entries: Sequence[tuple[Mapping[str, Any], str, str, str, str]],
) -> None:
    """Install a complete synthetic EventLedger and assignment-lineage sidecar.

    Each entry is (record, record_kind, event_type, target_type, target_id).
    Payload objects and catalogue indexes are installed by the caller.
    """
    if not entries:
        raise ValueError("reader fixture requires at least one EventLedger event")

    port.files[TAXONOMY_SCHEMA_PATH] = canonical_json_bytes(TAXONOMY_SCHEMA)
    event_pairs: list[tuple[str, str]] = []
    lineage = FacetAssignmentLineageIndex.create_empty(commit_sha=port.branch_head())
    previous_event_sha: str | None = None

    facets = {
        facet.get("facet_id"): facet
        for facet in taxonomy.get("facets", [])
        if isinstance(facet, Mapping)
    }

    for sequence, (record, record_kind, event_type, target_type, target_id) in enumerate(entries, 1):
        payload_bytes = canonical_json_bytes(dict(record))
        payload_sha = content_digest(payload_bytes)
        event_id = f"reader-fixture.{sequence:06d}"
        created_at = record.get("created_at")
        if not isinstance(created_at, str) or not created_at:
            raise ValueError("reader fixture record has no creation timestamp")
        event = {
            "format": "sfra.memory.event.v1",
            "schema_version": 1,
            "event_id": event_id,
            "sequence": sequence,
            "event_type": event_type,
            "created_at": created_at,
            "actor": {"actor_type": "assistant", "actor_id": "synthetic-reader-fixture"},
            "target": {"target_type": target_type, "target_id": target_id},
            "payload_sha256": payload_sha,
            "previous_event_sha256": previous_event_sha,
            "metadata": {"record_kind": record_kind},
        }
        event_bytes = canonical_json_bytes(event)
        event_sha = content_digest(event_bytes)
        port.files[event_record_path(event_sha)] = event_bytes
        event_pairs.append((event_id, event_sha))
        previous_event_sha = event_sha

        if record_kind == "facet_assignment":
            facet = facets.get(record.get("facet_id"))
            cardinality_one = isinstance(facet, Mapping) and facet.get("cardinality") == "one"
            group_key = cardinality_group_key_for_assignment(
                record,
                cardinality_one=cardinality_one,
            )
            lineage.append_assignment_event(
                sequence=sequence,
                event_sha256=event_sha,
                assignment_sha256=payload_sha,
                assignment_id=record["assignment_id"],
                predecessor_assignment_id=record.get("supersedes"),
                cardinality_group_key=group_key,
                review_decision=record.get("state") != "proposed",
            )

    pair, root_bytes = build_event_ledger_indexes(event_pairs)
    for path, raw in pair.pending_updates().items():
        port.files[path] = raw
    root_sha = content_digest(root_bytes)
    port.files[event_ledger_root_path(root_sha)] = root_bytes

    last_event_id, last_event_sha = event_pairs[-1]
    head = {
        "format": "sfra.memory.event-ledger-head.v2",
        "schema_version": 2,
        "event_count": len(event_pairs),
        "sequence": len(event_pairs),
        "event_id_key": event_id_key(last_event_id),
        "event_sha256": last_event_sha,
        "previous_event_sha256": (
            event_pairs[-2][1] if len(event_pairs) > 1 else None
        ),
        "root_path": event_ledger_root_path(root_sha),
        "root_sha256": root_sha,
    }
    port.files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(head)

    for digest, raw in lineage.created_nodes.items():
        port.files[facet_assignment_lineage_node_path(digest)] = raw
    for path, raw in lineage.reference_blobs.items():
        port.files[path] = raw
    lineage_root_bytes = lineage.root_descriptor()
    lineage_root_sha = content_digest(lineage_root_bytes)
    port.files[facet_assignment_lineage_root_path(lineage_root_sha)] = lineage_root_bytes
    port.files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = build_facet_assignment_lineage_head(
        event_count=len(event_pairs),
        event_ledger_root_sha256=root_sha,
        lineage_root_bytes=lineage_root_bytes,
    )

    catalogue = __import__("json").loads(
        port.files["memory/v1/catalogue/current.json"]
    )
    catalogue["generation"] = len(event_pairs)
    catalogue["event_head"] = {
        "sequence": len(event_pairs),
        "event_id": last_event_id,
        "event_sha256": last_event_sha,
    }
    catalogue["updated_at"] = entries[-1][0]["created_at"]
    port.files["memory/v1/catalogue/current.json"] = canonical_json_bytes(catalogue)
