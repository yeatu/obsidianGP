"""Append-only SFRA memory object and event store."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import re
from typing import Any, Mapping, Protocol

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .facet_engine import FacetValidationError, validate_facet_assignment
from .github_gitdata import BranchConflict, MEMORY_BRANCH, MEMORY_ROOT, MAX_BLOB_BYTES

_MAX_RETRIES = 4
_ARTIFACT_CHUNK_BYTES = 480 * 1024
_MAX_ARTIFACT_BYTES = 20 * 1024 * 1024
_MAX_INLINE_INTERACTION_BYTES = 240 * 1024
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ID_FIELDS = {
    "knowledge_record": ("record_id", "knowledge-record.schema.json", "knowledge_records", "knowledge_record_added"),
    "interaction_record": ("interaction_id", "interaction-record.schema.json", "interaction_records", "interaction_record_added"),
    "computation_artifact": ("artifact_id", "computation-artifact.schema.json", "computation_artifacts", "computation_artifact_added"),
    "facet_assignment": ("assignment_id", "facet-assignment.schema.json", "facet_assignments", "facet_assignment_proposed"),
}
_EVENT_TYPES = {
    "knowledge_record_added",
    "interaction_record_added",
    "computation_artifact_added",
    "facet_assignment_proposed",
    "facet_assignment_reviewed",
    "decision_recorded",
}


class MemoryStoreError(RuntimeError):
    """Base class for memory persistence failures."""


class IdempotencyConflict(MemoryStoreError):
    """An idempotency key was reused for a different payload."""


class MemorySchemaError(MemoryStoreError):
    """A record does not validate against its versioned schema."""


class GitDataPort(Protocol):
    def branch_head(self, branch: str = MEMORY_BRANCH) -> str: ...
    def read_file(self, commit_sha: str, path: str) -> bytes | None: ...
    def commit_files(
        self,
        updates: Mapping[str, bytes],
        *,
        expected_head: str,
        message: str,
        branch: str = MEMORY_BRANCH,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class AppendResult:
    branch: str
    commit_sha: str
    logical_id: str
    object_sha256: str
    object_path: str
    event_id: str
    event_sha256: str
    sequence: int
    idempotent_replay: bool


class MemoryStore:
    """Validated, content-addressed memory writer with an append-only event chain."""

    def __init__(self, port: GitDataPort, *, max_retries: int = _MAX_RETRIES) -> None:
        if not 1 <= max_retries <= 10:
            raise ValueError("max_retries must be between 1 and 10")
        self.port = port
        self.max_retries = max_retries

    @staticmethod
    def _json_object(raw: bytes, label: str) -> dict[str, Any]:
        try:
            value = json.loads(raw.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MemoryStoreError(f"{label} is not valid UTF-8 JSON") from None
        if not isinstance(value, dict):
            raise MemoryStoreError(f"{label} must contain a JSON object")
        return value

    def _schema_validate(self, head: str, schema_name: str, record: dict[str, Any]) -> None:
        path = f"{MEMORY_ROOT}schemas/{schema_name}"
        raw_schema = self.port.read_file(head, path)
        if raw_schema is None:
            raise MemorySchemaError(f"required schema is missing: {schema_name}")
        schema = self._json_object(raw_schema, schema_name)
        try:
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(schema, format_checker=FormatChecker()).validate(record)
        except (SchemaError, ValidationError, TypeError, ValueError) as exc:
            # Do not echo record values or potentially sensitive content.
            raise MemorySchemaError(f"record failed validation against {schema_name}: {type(exc).__name__}") from None
        if schema_name == "facet-assignment.schema.json":
            self._validate_facet_assignment(head, record)

    def _validate_facet_assignment(self, head: str, record: dict[str, Any]) -> None:
        catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
        catalogue_raw = self.port.read_file(head, catalogue_path)
        if catalogue_raw is None:
            raise MemorySchemaError("facet assignment cannot resolve the memory catalogue")
        catalogue = self._json_object(catalogue_raw, "catalogue")
        taxonomy_ref = catalogue.get("taxonomy")
        if not isinstance(taxonomy_ref, dict):
            raise MemorySchemaError("facet assignment cannot resolve the current taxonomy")
        if (
            record.get("taxonomy", {}).get("taxonomy_id") != taxonomy_ref.get("taxonomy_id")
            or record.get("taxonomy", {}).get("version") != taxonomy_ref.get("version")
        ):
            raise MemorySchemaError("facet assignment references a non-current taxonomy version")
        taxonomy_path = taxonomy_ref.get("path")
        if not isinstance(taxonomy_path, str) or not taxonomy_path.startswith(f"{MEMORY_ROOT}taxonomy/"):
            raise MemorySchemaError("catalogue taxonomy path is outside the taxonomy root")
        taxonomy_raw = self.port.read_file(head, taxonomy_path)
        if taxonomy_raw is None:
            raise MemorySchemaError("current taxonomy object is missing")
        expected_hash = taxonomy_ref.get("sha256")
        if expected_hash is not None and content_digest(taxonomy_raw) != expected_hash:
            raise MemorySchemaError("current taxonomy digest does not match the catalogue")
        taxonomy = self._json_object(taxonomy_raw, "taxonomy")
        try:
            validate_facet_assignment(record, taxonomy)
        except FacetValidationError:
            raise MemorySchemaError("facet assignment does not match the current taxonomy") from None



    def append_interaction_record(
        self,
        record: Mapping[str, Any],
        *,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
    ) -> AppendResult:
        """Persist an interaction, externalizing large full transcripts into immutable chunks."""
        interaction = dict(record)
        entries = interaction.get("entries")
        if not isinstance(entries, list):
            raise ValueError("interaction entries must be a list")
        entries_bytes = canonical_json_bytes(entries)
        if len(entries_bytes) > _MAX_ARTIFACT_BYTES:
            raise MemoryStoreError("interaction transcript exceeds the configured total size limit")

        extra_objects: dict[str, bytes] = {}
        if len(entries_bytes) > _MAX_INLINE_INTERACTION_BYTES:
            parts: list[dict[str, Any]] = []
            for offset in range(0, len(entries_bytes), _ARTIFACT_CHUNK_BYTES):
                chunk = entries_bytes[offset : offset + _ARTIFACT_CHUNK_BYTES]
                chunk_digest = content_digest(chunk)
                chunk_path = (
                    f"{MEMORY_ROOT}interactions/chunks/{chunk_digest.split(':', 1)[1]}.bin"
                )
                extra_objects[chunk_path] = chunk
                parts.append({
                    "path": chunk_path,
                    "sha256": chunk_digest,
                    "byte_size": len(chunk),
                })
            interaction["entries"] = []
            interaction["transcript_payload"] = {
                "media_type": "application/vnd.sfra.interaction-entries+json",
                "sha256": content_digest(entries_bytes),
                "byte_size": len(entries_bytes),
                "parts": parts,
            }

        return self.append_record(
            interaction,
            record_kind="interaction_record",
            event_id=event_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=created_at,
            target_type="interaction",
            additional_objects=extra_objects,
        )

    def append_artifact_payload(
        self,
        record: Mapping[str, Any],
        payload: bytes,
        *,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
    ) -> AppendResult:
        """Persist an artifact manifest and immutable payload chunks atomically."""
        if not isinstance(payload, bytes) or not payload:
            raise ValueError("artifact payload must be non-empty bytes")
        if len(payload) > _MAX_ARTIFACT_BYTES:
            raise MemoryStoreError("artifact payload exceeds the configured total size limit")

        artifact = dict(record)
        payload_meta = artifact.get("payload")
        if not isinstance(payload_meta, Mapping):
            raise ValueError("artifact payload metadata must be an object")
        media_type = payload_meta.get("media_type")
        if not isinstance(media_type, str) or not media_type:
            raise ValueError("artifact media_type is required")

        parts: list[dict[str, Any]] = []
        extra_objects: dict[str, bytes] = {}
        for offset in range(0, len(payload), _ARTIFACT_CHUNK_BYTES):
            chunk = payload[offset : offset + _ARTIFACT_CHUNK_BYTES]
            chunk_digest = content_digest(chunk)
            chunk_path = (
                f"{MEMORY_ROOT}artifacts/chunks/{chunk_digest.split(':', 1)[1]}.bin"
            )
            extra_objects[chunk_path] = chunk
            parts.append({
                "path": chunk_path,
                "sha256": chunk_digest,
                "byte_size": len(chunk),
            })

        artifact["payload"] = {
            "media_type": media_type,
            "sha256": content_digest(payload),
            "byte_size": len(payload),
            "parts": parts,
        }
        return self.append_record(
            artifact,
            record_kind="computation_artifact",
            event_id=event_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=created_at,
            target_type="artifact",
            additional_objects=extra_objects,
        )

    @staticmethod
    def _parse_time(value: Any) -> datetime:
        if not isinstance(value, str):
            raise ValueError("created_at must be an ISO 8601 timestamp")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("created_at must be an ISO 8601 timestamp") from None
        if parsed.tzinfo is None:
            raise ValueError("created_at must include a timezone")
        return parsed

    def append_record(
        self,
        record: Mapping[str, Any],
        *,
        record_kind: str,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
        target_type: str,
        additional_objects: Mapping[str, bytes] | None = None,
    ) -> AppendResult:
        if record_kind not in _ID_FIELDS:
            raise ValueError("unsupported record_kind")
        if not _EVENT_ID_RE.fullmatch(event_id or ""):
            raise ValueError("event_id must be a stable 1-128 character idempotency key")
        if actor_type not in {"user", "assistant", "system", "tool"} or not actor_id:
            raise ValueError("actor identity is invalid")
        if not isinstance(target_type, str) or not target_type:
            raise ValueError("target_type is required")
        timestamp = self._parse_time(created_at)
        id_field, schema_name, catalogue_key, default_event_type = _ID_FIELDS[record_kind]
        if record_kind == "facet_assignment":
            event_type = (
                "facet_assignment_proposed"
                if record.get("state") == "proposed"
                else "facet_assignment_reviewed"
            )
        elif record_kind == "interaction_record" and (
            bool(record.get("decisions"))
            or any(
                item.get("entry_type") == "decision"
                for item in (record.get("entries") or [])
                if isinstance(item, dict)
            )
        ):
            event_type = "decision_recorded"
        else:
            event_type = default_event_type
        if event_type not in _EVENT_TYPES:
            raise ValueError("unsupported event type")

        supplied = dict(record)
        computed_logical_id = logical_record_id(supplied, id_field)
        existing_id = supplied.get(id_field)
        if existing_id is not None and existing_id != computed_logical_id:
            raise IdempotencyConflict("supplied logical ID does not match the record content")
        supplied[id_field] = computed_logical_id
        object_bytes = canonical_json_bytes(supplied)
        if len(object_bytes) > MAX_BLOB_BYTES:
            raise MemoryStoreError("record exceeds the single-object size limit")
        object_sha = content_digest(object_bytes)
        object_path = f"{MEMORY_ROOT}objects/sha256/{object_sha.split(':', 1)[1]}.json"
        event_path = f"{MEMORY_ROOT}events/{event_id}.json"
        extra_objects = dict(additional_objects or {})
        for extra_path, extra_payload in extra_objects.items():
            if not isinstance(extra_path, str) or not re.fullmatch(
                r"memory/v1/(?:artifacts|interactions)/chunks/[0-9a-f]{64}\.bin", extra_path
            ):
                raise ValueError("additional objects are restricted to content-addressed memory chunks")
            if not isinstance(extra_payload, bytes) or not extra_payload or len(extra_payload) > MAX_BLOB_BYTES:
                raise ValueError("artifact chunks must be non-empty bounded byte strings")
            chunk_namespace = (
                "interactions"
                if extra_path.startswith("memory/v1/interactions/chunks/")
                else "artifacts"
            )
            expected_chunk_path = (
                f"memory/v1/{chunk_namespace}/chunks/{content_digest(extra_payload).split(':', 1)[1]}.bin"
            )
            if extra_path != expected_chunk_path:
                raise ValueError("artifact chunk path does not match its SHA-256 content identity")

        for _attempt in range(self.max_retries):
            head = self.port.branch_head(MEMORY_BRANCH)
            self._schema_validate(head, schema_name, supplied)
            for extra_path, extra_payload in extra_objects.items():
                observed_extra = self.port.read_file(head, extra_path)
                if observed_extra is not None and observed_extra != extra_payload:
                    raise MemoryStoreError("content-addressed artifact chunk collision")

            prior_event = self.port.read_file(head, event_path)
            if prior_event is not None:
                event = self._json_object(prior_event, "existing event")
                if event.get("payload_sha256") != object_sha:
                    raise IdempotencyConflict("event_id already belongs to a different payload")
                observed_object = self.port.read_file(head, object_path)
                if observed_object != object_bytes:
                    raise MemoryStoreError("idempotent event points to a missing or inconsistent object")
                for extra_path, extra_payload in extra_objects.items():
                    if self.port.read_file(head, extra_path) != extra_payload:
                        raise MemoryStoreError("idempotent artifact event points to a missing or inconsistent chunk")
                return AppendResult(
                    branch=MEMORY_BRANCH,
                    commit_sha=head,
                    logical_id=computed_logical_id,
                    object_sha256=object_sha,
                    object_path=object_path,
                    event_id=event_id,
                    event_sha256=content_digest(prior_event),
                    sequence=int(event["sequence"]),
                    idempotent_replay=True,
                )

            catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
            ledger_path = f"{MEMORY_ROOT}ledger/HEAD.json"
            catalogue_raw = self.port.read_file(head, catalogue_path)
            ledger_raw = self.port.read_file(head, ledger_path)
            if catalogue_raw is None or ledger_raw is None:
                raise MemoryStoreError("memory catalogue or event head is missing")
            catalogue = self._json_object(catalogue_raw, "catalogue")
            ledger = self._json_object(ledger_raw, "event head")
            if catalogue.get("branch") != MEMORY_BRANCH or catalogue.get("root") != "memory/v1":
                raise MemoryStoreError("catalogue branch/root identity mismatch")
            if catalogue.get("generation") != ledger.get("sequence"):
                raise MemoryStoreError("catalogue generation and event sequence diverged")
            if catalogue_key not in catalogue or not isinstance(catalogue[catalogue_key], list):
                raise MemoryStoreError(f"catalogue does not support {record_kind}")

            existing_object = self.port.read_file(head, object_path)
            if existing_object is not None and existing_object != object_bytes:
                raise MemoryStoreError("content-addressed object path collision")

            sequence = int(ledger.get("sequence", 0)) + 1
            previous_event_sha = ledger.get("event_sha256")
            event = {
                "format": "sfra.memory.event.v1",
                "schema_version": 1,
                "event_id": event_id,
                "sequence": sequence,
                "event_type": event_type,
                "created_at": created_at,
                "actor": {"actor_type": actor_type, "actor_id": actor_id},
                "target": {"target_type": target_type, "target_id": computed_logical_id},
                "payload_sha256": object_sha,
                "previous_event_sha256": previous_event_sha,
                "metadata": {"record_kind": record_kind},
            }
            event_bytes = canonical_json_bytes(event)
            event_sha = content_digest(event_bytes)
            head_data = {
                "format": "sfra.memory.event-head.v1",
                "schema_version": 1,
                "sequence": sequence,
                "event_id": event_id,
                "event_sha256": event_sha,
                "previous_event_sha256": previous_event_sha,
            }
            catalogue[catalogue_key] = list(catalogue[catalogue_key])
            if object_sha not in catalogue[catalogue_key]:
                catalogue[catalogue_key].append(object_sha)
            catalogue["generation"] = sequence
            catalogue["event_head"] = {
                "sequence": sequence,
                "event_id": event_id,
                "event_sha256": event_sha,
            }
            catalogue["updated_at"] = created_at

            updates = dict(extra_objects)
            updates.update({
                object_path: object_bytes,
                event_path: event_bytes,
                ledger_path: canonical_json_bytes(head_data),
                catalogue_path: canonical_json_bytes(catalogue),
            })
            try:
                commit_sha = self.port.commit_files(
                    updates,
                    expected_head=head,
                    message=f"SFRA memory: {record_kind} {computed_logical_id}",
                    branch=MEMORY_BRANCH,
                )
            except BranchConflict:
                continue
            return AppendResult(
                branch=MEMORY_BRANCH,
                commit_sha=commit_sha,
                logical_id=computed_logical_id,
                object_sha256=object_sha,
                object_path=object_path,
                event_id=event_id,
                event_sha256=event_sha,
                sequence=sequence,
                idempotent_replay=False,
            )
        raise BranchConflict("memory branch changed during each bounded write attempt")
