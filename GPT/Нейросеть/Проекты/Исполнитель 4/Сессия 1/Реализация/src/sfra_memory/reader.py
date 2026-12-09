"""Read-only restoration of durable SFRA interaction and computation memory."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from .canonical import content_digest
from .facet_engine import (
    FacetValidationError,
    filter_candidates_by_facets,
    validate_facet_assignment,
    validate_taxonomy,
)
from .github_gitdata import MEMORY_BRANCH, MEMORY_ROOT, MAX_BLOB_BYTES
from .store import GitDataPort

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_MAX_INTERACTION_RECORDS = 1000
_MAX_KNOWLEDGE_RECORDS = 1000
_MAX_FACET_ASSIGNMENTS = 5000
_ARTIFACT_KINDS = frozenset({
    "e1_index_snapshot",
    "e2_search_index",
    "entity_registry",
    "intermediate_result",
    "retrieval_result",
    "b1_context_pack",
    "snapshot_bundle",
    "diagnostics",
    "other",
    "snapshot_manifest",
})


class MemoryReadError(RuntimeError):
    """A durable memory object is missing or fails integrity checks."""


class MemoryReader:
    """Read immutable memory records from one exact sfra-memory commit."""

    def __init__(self, port: GitDataPort) -> None:
        self.port = port

    @staticmethod
    def _json_object(raw: bytes, label: str) -> dict[str, Any]:
        try:
            value = json.loads(raw.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MemoryReadError(f"{label} is not valid UTF-8 JSON") from None
        if not isinstance(value, dict):
            raise MemoryReadError(f"{label} must be a JSON object")
        return value

    def _snapshot(self, commit_sha: str | None = None) -> tuple[str, dict[str, Any]]:
        head = commit_sha or self.port.branch_head(MEMORY_BRANCH)
        if not isinstance(head, str) or not _GIT_SHA_RE.fullmatch(head):
            raise MemoryReadError("memory commit identity is invalid")
        raw = self.port.read_file(head, f"{MEMORY_ROOT}catalogue/current.json")
        if raw is None:
            raise MemoryReadError("memory catalogue is missing at the requested commit")
        catalogue = self._json_object(raw, "memory catalogue")
        if catalogue.get("branch") != MEMORY_BRANCH or catalogue.get("root") != "memory/v1":
            raise MemoryReadError("memory catalogue branch/root identity mismatch")
        return head, catalogue

    def _load_object(self, head: str, object_sha256: str) -> dict[str, Any]:
        if not isinstance(object_sha256, str) or not _SHA256_RE.fullmatch(object_sha256):
            raise MemoryReadError("object reference is not an exact SHA-256 identity")
        path = f"{MEMORY_ROOT}objects/sha256/{object_sha256.split(':', 1)[1]}.json"
        raw = self.port.read_file(head, path)
        if raw is None:
            raise MemoryReadError("referenced immutable memory object is missing")
        if content_digest(raw) != object_sha256:
            raise MemoryReadError("memory object digest verification failed")
        return self._json_object(raw, "memory object")


    def _load_current_taxonomy(
        self,
        head: str,
        catalogue: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Load and validate the exact taxonomy snapshot referenced by the catalogue."""
        taxonomy_ref = catalogue.get("taxonomy")
        if not isinstance(taxonomy_ref, Mapping):
            raise MemoryReadError("memory catalogue taxonomy reference is invalid")
        taxonomy_id = taxonomy_ref.get("taxonomy_id")
        version = taxonomy_ref.get("version")
        path = taxonomy_ref.get("path")
        expected_digest = taxonomy_ref.get("sha256")
        if (
            not isinstance(taxonomy_id, str)
            or not taxonomy_id
            or type(version) is not int
            or version < 1
            or not isinstance(path, str)
            or not path.startswith(f"{MEMORY_ROOT}taxonomy/")
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            raise MemoryReadError("memory catalogue taxonomy identity or path is invalid")
        if expected_digest is not None and (
            not isinstance(expected_digest, str) or not _SHA256_RE.fullmatch(expected_digest)
        ):
            raise MemoryReadError("memory catalogue taxonomy digest is invalid")
        raw = self.port.read_file(head, path)
        if raw is None:
            raise MemoryReadError("current facet taxonomy object is missing")
        if expected_digest is not None and content_digest(raw) != expected_digest:
            raise MemoryReadError("current facet taxonomy digest verification failed")
        taxonomy = self._json_object(raw, "facet taxonomy")
        if taxonomy.get("taxonomy_id") != taxonomy_id or taxonomy.get("version") != version:
            raise MemoryReadError("taxonomy content identity differs from the catalogue pointer")
        try:
            validate_taxonomy(taxonomy)
        except FacetValidationError:
            raise MemoryReadError("current facet taxonomy failed structural validation") from None
        return taxonomy

    def _load_facet_assignment(
        self,
        head: str,
        digest: str,
        taxonomy: Mapping[str, Any],
    ) -> dict[str, Any]:
        assignment = self._load_object(head, digest)
        if assignment.get("format") != "sfra.facet-assignment.v1":
            raise MemoryReadError("facet assignment reference points to a different record type")
        try:
            validate_facet_assignment(assignment, taxonomy)
        except FacetValidationError:
            raise MemoryReadError("facet assignment does not validate against the current taxonomy") from None
        return assignment

    @staticmethod
    def _assignment_targets_record(
        assignment: Mapping[str, Any],
        record: Mapping[str, Any],
    ) -> bool:
        target = assignment.get("target")
        if not isinstance(target, Mapping):
            return False
        target_id = target.get("target_id")
        candidates = {record.get("record_id")}
        source = record.get("source")
        if isinstance(source, Mapping):
            candidates.update({
                source.get("path"),
                source.get("node_id"),
                source.get("content_hash"),
                source.get("document_hash"),
            })
        candidates.discard(None)
        return target_id in candidates

    def list_facet_assignments(
        self,
        *,
        target_id: str | None = None,
        states: tuple[str, ...] | None = None,
        limit: int | None = None,
        commit_sha: str | None = None,
    ) -> list[dict[str, Any]]:
        """List assignments belonging to the exact current taxonomy version."""
        if limit is not None and (type(limit) is not int or not 1 <= limit <= _MAX_FACET_ASSIGNMENTS):
            raise ValueError("limit must be between 1 and 5000")
        head, catalogue = self._snapshot(commit_sha)
        taxonomy = self._load_current_taxonomy(head, catalogue)
        digests = catalogue.get("facet_assignments", [])
        if not isinstance(digests, list) or len(digests) > _MAX_FACET_ASSIGNMENTS:
            raise MemoryReadError("catalogue facet_assignments exceeds its bounded read contract")
        result: list[dict[str, Any]] = []
        for digest in digests:
            assignment = self._load_facet_assignment(head, digest, taxonomy)
            target = assignment.get("target", {})
            if target_id is not None and target.get("target_id") != target_id:
                continue
            if states is not None and assignment.get("state") not in states:
                continue
            result.append({"object_sha256": digest, "record": assignment})
        return result[-limit:] if limit is not None else result

    def list_knowledge_records(
        self,
        *,
        limit: int | None = None,
        commit_sha: str | None = None,
    ) -> list[dict[str, Any]]:
        """Load knowledge records and hydrate their exact referenced facet assignments."""
        if limit is not None and (type(limit) is not int or not 1 <= limit <= _MAX_KNOWLEDGE_RECORDS):
            raise ValueError("limit must be between 1 and 1000")
        head, catalogue = self._snapshot(commit_sha)
        taxonomy = self._load_current_taxonomy(head, catalogue)
        digests = catalogue.get("knowledge_records", [])
        if not isinstance(digests, list) or len(digests) > _MAX_KNOWLEDGE_RECORDS:
            raise MemoryReadError("catalogue knowledge_records exceeds its bounded read contract")

        result: list[dict[str, Any]] = []
        for digest in digests:
            record = self._load_object(head, digest)
            if record.get("format") != "sfra.knowledge-record.v1":
                raise MemoryReadError("knowledge catalogue points to a different record type")
            raw_refs = record.get("facet_assignments", [])
            if not isinstance(raw_refs, list) or len(raw_refs) > _MAX_FACET_ASSIGNMENTS:
                raise MemoryReadError("knowledge record facet reference list is invalid or oversized")
            assignments: list[dict[str, Any]] = []
            seen: set[str] = set()
            for assignment_digest in raw_refs:
                if assignment_digest in seen:
                    raise MemoryReadError("knowledge record contains duplicate facet assignment references")
                seen.add(assignment_digest)
                assignment = self._load_facet_assignment(head, assignment_digest, taxonomy)
                if not self._assignment_targets_record(assignment, record):
                    raise MemoryReadError("facet assignment target does not match its knowledge record")
                assignments.append(assignment)
            result.append({
                "object_sha256": digest,
                "record": record,
                "facet_assignments": assignments,
            })
        return result[-limit:] if limit is not None else result

    def query_knowledge_records(
        self,
        required_facets: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        *,
        mode: str = "all",
        exclude: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        states: tuple[str, ...] = ("confirmed",),
        include_descendants: bool = False,
        limit: int = 100,
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Query hydrated knowledge records using the current, versioned facet taxonomy."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        head, catalogue = self._snapshot(commit_sha)
        taxonomy = self._load_current_taxonomy(head, catalogue)
        records = self.list_knowledge_records(commit_sha=head)
        selected = filter_candidates_by_facets(
            records,
            required_facets,
            mode=mode,
            exclude=exclude,
            states=states,
            taxonomy=taxonomy,
            include_descendants=include_descendants,
        )
        return {
            "format": "sfra.knowledge-query-result.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "taxonomy_id": taxonomy["taxonomy_id"],
            "taxonomy_version": taxonomy["version"],
            "match_mode": mode,
            "assignment_states": list(states),
            "results": selected[:limit],
            "total_matches": len(selected),
        }

    def list_interactions(
        self,
        *,
        session_id: str | None = None,
        states: tuple[str, ...] | None = None,
        limit: int | None = None,
        commit_sha: str | None = None,
    ) -> list[dict[str, Any]]:
        """List persisted interactions in a pinned memory snapshot."""
        if limit is not None and (type(limit) is not int or not 1 <= limit <= _MAX_INTERACTION_RECORDS):
            raise ValueError("limit must be between 1 and 1000")
        head, catalogue = self._snapshot(commit_sha)
        digests = catalogue.get("interaction_records", [])
        if not isinstance(digests, list):
            raise MemoryReadError("catalogue interaction_records is invalid")
        if len(digests) > _MAX_INTERACTION_RECORDS:
            raise MemoryReadError("interaction catalogue exceeds the bounded read limit")

        records: list[dict[str, Any]] = []
        for digest in digests:
            record = self._load_object(head, digest)
            if record.get("format") != "sfra.interaction-record.v1":
                raise MemoryReadError("interaction catalogue points to a different record type")
            if session_id is not None and record.get("session_id") != session_id:
                continue
            if states is not None and record.get("state") not in states:
                continue
            records.append({"object_sha256": digest, "record": record})
        records.sort(
            key=lambda item: (
                item["record"].get("session_id", ""),
                item["record"].get("sequence", 0),
                item["record"].get("created_at", ""),
            )
        )
        return records[-limit:] if limit is not None else records


    def _load_interaction_entries(
        self,
        head: str,
        record: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Load inline or chunked transcript entries with exact digest verification."""
        entries = record.get("entries", [])
        manifest = record.get("transcript_payload")
        if manifest is None:
            if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
                raise MemoryReadError("interaction record entries are invalid")
            return entries
        if not isinstance(manifest, Mapping):
            raise MemoryReadError("interaction transcript manifest is invalid")
        if manifest.get("media_type") != "application/vnd.sfra.interaction-entries+json":
            raise MemoryReadError("interaction transcript media type is unsupported")
        parts = manifest.get("parts")
        total_size = manifest.get("byte_size")
        total_sha = manifest.get("sha256")
        if (
            not isinstance(parts, list)
            or not parts
            or type(total_size) is not int
            or not 1 <= total_size <= 20 * 1024 * 1024
            or not isinstance(total_sha, str)
            or not _SHA256_RE.fullmatch(total_sha)
        ):
            raise MemoryReadError("interaction transcript manifest bounds or digest are invalid")
        prefix = f"{MEMORY_ROOT}interactions/chunks/"
        chunks: list[bytes] = []
        for part in parts:
            if not isinstance(part, Mapping):
                raise MemoryReadError("interaction transcript chunk descriptor is invalid")
            digest = part.get("sha256")
            path = part.get("path")
            byte_size = part.get("byte_size")
            if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
                raise MemoryReadError("interaction transcript chunk digest is invalid")
            expected_path = f"{prefix}{digest.split(':', 1)[1]}.bin"
            if not isinstance(path, str) or path != expected_path:
                raise MemoryReadError("interaction transcript path does not match its digest")
            if type(byte_size) is not int or not 1 <= byte_size <= MAX_BLOB_BYTES:
                raise MemoryReadError("interaction transcript chunk size is invalid")
            chunk = self.port.read_file(head, path)
            if chunk is None or len(chunk) != byte_size or content_digest(chunk) != digest:
                raise MemoryReadError("interaction transcript chunk integrity verification failed")
            chunks.append(chunk)
        combined = b"".join(chunks)
        if len(combined) != total_size or content_digest(combined) != total_sha:
            raise MemoryReadError("complete interaction transcript integrity verification failed")
        try:
            decoded = json.loads(combined.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MemoryReadError("interaction transcript payload is not valid UTF-8 JSON") from None
        if not isinstance(decoded, list) or any(not isinstance(item, dict) for item in decoded):
            raise MemoryReadError("interaction transcript payload must be an array of entry objects")
        return decoded

    def restore_session(
        self,
        session_id: str,
        *,
        include_transcript: bool = True,
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Restore session records, optionally including complete persisted entries."""
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id is required")
        head, _ = self._snapshot(commit_sha)
        found = self.list_interactions(session_id=session_id, commit_sha=head)
        if not found:
            raise MemoryReadError("requested session does not exist in durable memory")

        restored: list[dict[str, Any]] = []
        for item in found:
            record = item["record"]
            entries = (
                self._load_interaction_entries(head, record)
                if include_transcript
                else []
            )
            selected_entries = entries if include_transcript else []
            decisions = [
                {"entry_id": entry.get("entry_id"), "content": entry.get("content")}
                for entry in entries
                if isinstance(entry, Mapping) and entry.get("entry_type") == "decision"
            ]
            restored.append({
                "interaction_id": record.get("interaction_id"),
                "object_sha256": item["object_sha256"],
                "sequence": record.get("sequence"),
                "capture_mode": record.get("capture_mode"),
                "created_at": record.get("created_at"),
                "summary": record.get("summary"),
                "state": record.get("state"),
                "decisions": decisions,
                "open_questions": list(record.get("open_questions", [])),
                "intents": list(record.get("intents", [])),
                "entries": selected_entries,
                "source_commit_sha": record.get("source_commit_sha"),
            })
        return {
            "format": "sfra.interaction-context.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "session_id": session_id,
            "records": restored,
            "include_transcript": include_transcript,
        }

    def build_recent_context(
        self,
        *,
        limit: int = 20,
        include_transcripts: bool = False,
        states: tuple[str, ...] | None = ("open",),
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Build a compact context block from recent durable interaction records."""
        head, _ = self._snapshot(commit_sha)
        records = self.list_interactions(states=states, limit=limit, commit_sha=head)
        sessions: list[dict[str, Any]] = []
        decisions: list[dict[str, Any]] = []
        open_questions: list[dict[str, Any]] = []
        for item in records:
            record = item["record"]
            record_ref = item["object_sha256"]
            entries = self._load_interaction_entries(head, record)
            for question in record.get("open_questions", []):
                open_questions.append({
                    "session_id": record.get("session_id"),
                    "interaction_ref": record_ref,
                    "question": question,
                })
            for entry in entries:
                if isinstance(entry, Mapping) and entry.get("entry_type") == "decision":
                    decisions.append({
                        "session_id": record.get("session_id"),
                        "interaction_ref": record_ref,
                        "entry_id": entry.get("entry_id"),
                        "decision": entry.get("content"),
                    })
            sessions.append({
                "session_id": record.get("session_id"),
                "sequence": record.get("sequence"),
                "interaction_ref": record_ref,
                "summary": record.get("summary"),
                "intents": list(record.get("intents", [])),
                "state": record.get("state"),
                "entries": entries if include_transcripts else [],
            })
        return {
            "format": "sfra.interaction-context.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "sessions": sessions,
            "decisions": decisions,
            "open_questions": open_questions,
            "includes_transcripts": include_transcripts,
        }

    def list_artifacts(self, *, commit_sha: str | None = None) -> list[dict[str, Any]]:
        head, catalogue = self._snapshot(commit_sha)
        digests = catalogue.get("computation_artifacts", [])
        if not isinstance(digests, list):
            raise MemoryReadError("catalogue computation_artifacts is invalid")
        result: list[dict[str, Any]] = []
        for digest in digests:
            record = self._load_object(head, digest)
            if record.get("format") != "sfra.computation-artifact.v1":
                raise MemoryReadError("artifact catalogue points to a different record type")
            result.append({"object_sha256": digest, "record": record})
        return result

    def query_artifacts(
        self,
        *,
        artifact_kind: str | None = None,
        source_commit_sha: str | None = None,
        snapshot_id: str | None = None,
        producer_component: str | None = None,
        node_id: str | None = None,
        interaction_ref: str | None = None,
        limit: int = 100,
        commit_sha: str | None = None,
    ) -> list[dict[str, Any]]:
        """Find exact artifact records by provenance and links, newest entry first.

        The memory commit pins the snapshot being queried. Source commit and
        snapshot ID filter the source revision captured by each artifact.
        Payload bytes remain separate and must be loaded with load_artifact_payload().
        """
        if artifact_kind is not None and (
            not isinstance(artifact_kind, str) or artifact_kind not in _ARTIFACT_KINDS
        ):
            raise ValueError("artifact_kind is not a supported computation artifact kind")
        if source_commit_sha is not None and (
            not isinstance(source_commit_sha, str)
            or not _GIT_SHA_RE.fullmatch(source_commit_sha)
        ):
            raise ValueError("source_commit_sha must be a lowercase 40-character Git SHA")
        if snapshot_id is not None and (
            not isinstance(snapshot_id, str) or not _SHA256_RE.fullmatch(snapshot_id)
        ):
            raise ValueError("snapshot_id must be sha256:<64 lowercase hex>")
        if interaction_ref is not None and (
            not isinstance(interaction_ref, str) or not _SHA256_RE.fullmatch(interaction_ref)
        ):
            raise ValueError("interaction_ref must be sha256:<64 lowercase hex>")
        for value, name in (
            (producer_component, "producer_component"),
            (node_id, "node_id"),
        ):
            if value is not None and (
                not isinstance(value, str) or not value or value != value.strip()
            ):
                raise ValueError(f"{name} must be a non-empty trimmed string")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer between 1 and 500")

        # Catalogue entries are append-only; reverse them to return the newest
        # matching immutable artifacts first without consulting mutable timestamps.
        head, catalogue = self._snapshot(commit_sha)
        digests = catalogue.get("computation_artifacts", [])
        if not isinstance(digests, list):
            raise MemoryReadError("catalogue computation_artifacts is invalid")

        result: list[dict[str, Any]] = []
        for digest in reversed(digests):
            record = self._load_object(head, digest)
            if record.get("format") != "sfra.computation-artifact.v1":
                raise MemoryReadError("artifact catalogue points to a different record type")
            kind = record.get("artifact_kind")
            source = record.get("source_binding")
            producer = record.get("producer")
            if not isinstance(kind, str) or kind not in _ARTIFACT_KINDS or not isinstance(source, Mapping) or not isinstance(producer, Mapping):
                raise MemoryReadError("computation artifact metadata is malformed")

            if artifact_kind is not None and kind != artifact_kind:
                continue
            if source_commit_sha is not None and source.get("commit_sha") != source_commit_sha:
                continue
            if snapshot_id is not None and source.get("snapshot_id") != snapshot_id:
                continue
            if producer_component is not None and producer.get("component") != producer_component:
                continue

            if node_id is not None:
                refs = record.get("node_refs", [])
                if not isinstance(refs, list) or any(
                    not isinstance(item, Mapping) or not isinstance(item.get("node_id"), str)
                    for item in refs
                ):
                    raise MemoryReadError("computation artifact node_refs are malformed")
                if not any(item.get("node_id") == node_id for item in refs):
                    continue

            if interaction_ref is not None:
                refs = record.get("interaction_refs", [])
                if not isinstance(refs, list) or any(
                    not isinstance(item, str) or not _SHA256_RE.fullmatch(item)
                    for item in refs
                ):
                    raise MemoryReadError("computation artifact interaction_refs are malformed")
                if interaction_ref not in refs:
                    continue

            result.append({"object_sha256": digest, "record": record})
            if len(result) >= limit:
                break
        return result

    def load_artifact_payload(
        self,
        artifact_sha256: str,
        *,
        commit_sha: str | None = None,
    ) -> bytes:
        """Read and verify every chunk of one exact computation artifact."""
        head, _ = self._snapshot(commit_sha)
        artifact = self._load_object(head, artifact_sha256)
        payload = artifact.get("payload")
        if not isinstance(payload, Mapping):
            raise MemoryReadError("artifact payload manifest is invalid")
        parts = payload.get("parts")
        total_size = payload.get("byte_size")
        if not isinstance(parts, list) or not parts:
            raise MemoryReadError("artifact has no payload parts")
        if type(total_size) is not int or not 1 <= total_size <= 20 * 1024 * 1024:
            raise MemoryReadError("artifact total byte size is outside the configured limit")

        chunks: list[bytes] = []
        for part in parts:
            if not isinstance(part, Mapping):
                raise MemoryReadError("artifact part descriptor is invalid")
            path = part.get("path")
            digest = part.get("sha256")
            byte_size = part.get("byte_size")
            prefix = f"{MEMORY_ROOT}artifacts/chunks/"
            if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
                raise MemoryReadError("artifact part digest identity is invalid")
            expected_path = f"{prefix}{digest.split(':', 1)[1]}.bin"
            if not isinstance(path, str) or path != expected_path:
                raise MemoryReadError("artifact part path does not match its digest identity")
            if type(byte_size) is not int or not 1 <= byte_size <= MAX_BLOB_BYTES:
                raise MemoryReadError("artifact part byte size is invalid")
            chunk = self.port.read_file(head, path)
            if chunk is None or len(chunk) != byte_size or content_digest(chunk) != digest:
                raise MemoryReadError("artifact chunk integrity verification failed")
            chunks.append(chunk)
        combined = b"".join(chunks)
        if len(combined) != payload.get("byte_size") or content_digest(combined) != payload.get("sha256"):
            raise MemoryReadError("complete artifact payload integrity verification failed")
        return combined
