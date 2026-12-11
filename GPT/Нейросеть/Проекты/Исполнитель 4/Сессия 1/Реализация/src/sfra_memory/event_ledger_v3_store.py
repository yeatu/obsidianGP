"""Candidate-only Store append path for payload-capable EventLedger v3 records."""
from __future__ import annotations

import json
import re
from importlib.resources import files as resource_files
from typing import Any, Mapping

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .catalogue_index import CatalogueIndexError, CatalogueIndexPair
from .event_ledger import (
    EVENT_LEDGER_HEAD_PATH, EventLedgerIndexError, event_id_key,
    event_payload_object_path, event_record_path, event_ledger_root_path,
)
from .event_ledger_payload_contract import EVENT_LEDGER_V3_FORMAT, PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
from .event_ledger_v3_writer_index import EventLedgerV3IndexWriter, EventLedgerV3WriterError
from .facet_assignment_lineage import FACET_ASSIGNMENT_LINEAGE_HEAD_PATH
from .github_gitdata import BranchConflict, MEMORY_BRANCH, MEMORY_ROOT, MAX_BLOB_BYTES
from .payload_chunk_location_objects import (
    PayloadChunkLocationObjectError, build_payload_chunk_location_object,
    parse_payload_chunk_location_object,
)
from .payload_chunk_manifest import (
    PayloadChunkManifestError, parse_payload_chunk_manifest, verify_payload_chunk_manifest,
)


def _sha256_ref(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


def _open_v3_writer(store: Any, commit_sha: str, catalogue: Mapping[str, Any]):
    from .store import MemoryStoreError

    read = store._read_exact_candidate_file
    raw_head = read(commit_sha, EVENT_LEDGER_HEAD_PATH)
    generation = catalogue.get("generation")
    catalogue_tail = catalogue.get("event_head")
    if raw_head is None:
        legacy = read(commit_sha, f"{MEMORY_ROOT}ledger/HEAD.json")
        legacy = store._json_object(legacy, "legacy event head") if legacy is not None else None
        if (
            generation != 0 or catalogue_tail is not None or not isinstance(legacy, Mapping)
            or set(legacy) != {"event_id", "event_sha256", "format", "previous_event_sha256", "schema_version", "sequence"}
            or legacy.get("format") != "sfra.memory.event-head.v1"
            or type(legacy.get("schema_version")) is not int or legacy["schema_version"] != 1
            or type(legacy.get("sequence")) is not int or legacy["sequence"] != 0
            or any(legacy.get(k) is not None for k in ("event_id", "event_sha256", "previous_event_sha256"))
        ):
            raise MemoryStoreError("v3 bootstrap requires an empty candidate catalogue and empty legacy event head")
        return EventLedgerV3IndexWriter.empty_for_commit(store.port, commit_sha)

    head = store._json_object(raw_head, "v3 EventLedger HEAD")
    required = {
        "event_count", "event_id_key", "event_sha256", "format",
        "previous_event_sha256", "root_path", "root_sha256", "schema_version", "sequence",
    }
    count, sequence = head.get("event_count"), head.get("sequence")
    root_sha, event_id_sha, event_sha = head.get("root_sha256"), head.get("event_id_key"), head.get("event_sha256")
    previous_sha = head.get("previous_event_sha256")
    if (
        canonical_json_bytes(head) != raw_head or set(head) != required
        or head.get("format") != "sfra.memory.event-ledger-head.v2"
        or type(head.get("schema_version")) is not int or head["schema_version"] != 2
        or type(count) is not int or count < 0 or type(sequence) is not int
        or sequence != count or sequence != generation
        or not _sha256_ref(root_sha) or head.get("root_path") != event_ledger_root_path(root_sha)
        or (count == 0 and any(x is not None for x in (event_id_sha, event_sha, previous_sha)))
        or (count > 0 and (
            not _sha256_ref(event_id_sha) or not _sha256_ref(event_sha)
            or (previous_sha is not None and not _sha256_ref(previous_sha))
        ))
    ):
        raise MemoryStoreError("v3 EventLedger HEAD is malformed or diverges from candidate catalogue")

    root_raw = read(commit_sha, head["root_path"])
    if not isinstance(root_raw, bytes) or content_digest(root_raw) != root_sha:
        raise MemoryStoreError("v3 EventLedger root descriptor is missing or corrupt")
    try:
        writer = EventLedgerV3IndexWriter.from_root_descriptor(store.port, commit_sha, root_raw)
    except EventLedgerV3WriterError as exc:
        raise MemoryStoreError(f"candidate v3 root validation failed: {exc}") from None
    if writer.root_sha256 != root_sha or writer.event_count != count:
        raise MemoryStoreError("v3 EventLedger root digest/count disagrees with HEAD")

    if count == 0:
        if catalogue_tail is not None:
            raise MemoryStoreError("empty v3 EventLedger must have no catalogue event head")
    else:
        tail_raw = read(commit_sha, event_record_path(event_sha))
        if not isinstance(tail_raw, bytes) or content_digest(tail_raw) != event_sha:
            raise MemoryStoreError("v3 EventLedger tail event is missing or corrupt")
        tail = store._json_object(tail_raw, "v3 EventLedger tail event")
        tail_id = tail.get("event_id")
        if (
            canonical_json_bytes(tail) != tail_raw
            or tail.get("format") != "sfra.memory.event.v1"
            or type(tail.get("schema_version")) is not int or tail["schema_version"] != 1
            or type(tail.get("sequence")) is not int or tail["sequence"] != count
            or not isinstance(tail_id, str) or event_id_key(tail_id) != event_id_sha
            or tail.get("previous_event_sha256") != previous_sha
            or writer.event_digest_at_sequence(count) != event_sha
            or writer.event_digest_for_id(tail_id) != event_sha
            or not isinstance(catalogue_tail, Mapping)
            or set(catalogue_tail) != {"event_id", "event_sha256", "sequence"}
            or catalogue_tail.get("sequence") != count
            or catalogue_tail.get("event_id") != tail_id
            or catalogue_tail.get("event_sha256") != event_sha
        ):
            raise MemoryStoreError("v3 EventLedger tail, indexes and catalogue disagree")
        try:
            writer.verify_event(tail_id, event_sha, count)
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(f"v3 EventLedger tail index validation failed: {exc}") from None
    return writer


def _manifest(record: Mapping[str, Any], kind: str):
    if kind == "interaction_record":
        if "transcript_payload" not in record:
            if not isinstance(record.get("entries"), list):
                raise ValueError("inline interaction entries are invalid")
            return None
        raw, namespace, media = record.get("transcript_payload"), "interactions", "application/vnd.sfra.interaction-entries+json"
    else:
        raw, namespace, media = record.get("payload"), "artifacts", None
    parsed = parse_payload_chunk_manifest(raw, namespace=namespace, expected_media_type=media)
    if parsed.version != 2:
        raise PayloadChunkManifestError("EventLedger v3 requires explicit version-2 payload manifests")
    if kind == "interaction_record" and record.get("entries", []) != []:
        raise PayloadChunkManifestError("chunked interaction also contains inline transcript entries")
    return parsed


def append_record_v3(
    store: Any, record: Mapping[str, Any], *, record_kind: str, event_id: str,
    actor_type: str, actor_id: str, created_at: str, target_type: str,
    additional_objects: Mapping[str, bytes] | None = None,
):
    """Append interaction/artifact records to the isolated candidate EventLedger v3 path.

    This first Store slice excludes knowledge/facet assignments. It does not
    migrate v2 roots, alter v1, activate candidates, or write outside one
    expected-head commit to the candidate memory branch.
    """
    from .store import AppendResult, IdempotencyConflict, MemorySchemaError, MemoryStoreError, _EVENT_ID_RE, _ID_FIELDS

    if record_kind not in {"interaction_record", "computation_artifact"}:
        raise ValueError("v3 Store writer supports interaction_record and computation_artifact only")
    if not isinstance(event_id, str) or not _EVENT_ID_RE.fullmatch(event_id):
        raise ValueError("event_id must be a stable 1-128 character idempotency key")
    if (
        actor_type not in {"user", "assistant", "system", "tool"}
        or not isinstance(actor_id, str) or not actor_id
    ):
        raise ValueError("actor identity is invalid")
    if not isinstance(record, Mapping):
        raise ValueError("record must be a mapping")
    expected_target = "interaction" if record_kind == "interaction_record" else "artifact"
    if not isinstance(created_at, str) or target_type != expected_target:
        raise ValueError(f"{record_kind} events require created_at and target_type={expected_target!r}")
    store._parse_time(created_at)

    supplied = dict(record)
    id_field, schema_name, catalogue_key, default_event_type = _ID_FIELDS[record_kind]
    event_type = default_event_type
    if record_kind == "interaction_record" and (
        bool(supplied.get("decisions"))
        or any(isinstance(x, Mapping) and x.get("entry_type") == "decision" for x in (supplied.get("entries") or []))
    ):
        event_type = "decision_recorded"
    logical_id = logical_record_id(supplied, id_field)
    if supplied.get(id_field) is not None and supplied[id_field] != logical_id:
        raise IdempotencyConflict("supplied logical ID does not match the record content")
    supplied[id_field] = logical_id
    object_raw = canonical_json_bytes(supplied)
    if not object_raw or len(object_raw) > MAX_BLOB_BYTES:
        raise MemoryStoreError("record exceeds the single-object size limit")
    object_sha = content_digest(object_raw)
    object_path = f"{MEMORY_ROOT}objects/sha256/{object_sha.split(':', 1)[1]}.json"

    if additional_objects is not None and not isinstance(additional_objects, Mapping):
        raise ValueError("additional_objects must be a path-to-bytes mapping")
    extras = dict(additional_objects or {})
    try:
        manifest = _manifest(supplied, record_kind)
    except PayloadChunkManifestError as exc:
        raise MemoryStoreError(f"candidate v3 payload manifest validation failed: {exc}") from None
    paths = {p.path for p in manifest.parts} if manifest is not None else set()
    if set(extras) - paths:
        raise ValueError("additional_objects may contain only manifest-declared chunk paths")
    if any(not isinstance(p, str) or not isinstance(b, bytes) or not b or len(b) > MAX_BLOB_BYTES for p, b in extras.items()):
        raise ValueError("additional payload chunks must be non-empty bounded byte strings")

    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue_schema_path = resource_files("sfra_memory").joinpath("schemas/catalogue-v2.schema.json")
    for _attempt in range(store.max_retries):
        head = store.port.branch_head(MEMORY_BRANCH)
        store._schema_validate(head, schema_name, supplied)
        read = store._read_exact_candidate_file
        raw_catalogue = read(head, catalogue_path)
        if raw_catalogue is None:
            raise MemoryStoreError("candidate catalogue is missing")
        catalogue = store._json_object(raw_catalogue, "candidate catalogue")
        if (
            catalogue.get("format") != "sfra.memory.catalogue.v2"
            or type(catalogue.get("schema_version")) is not int or catalogue["schema_version"] != 2
            or catalogue.get("branch") != MEMORY_BRANCH or catalogue.get("root") != "memory/v1"
        ):
            raise MemoryStoreError("v3 Store writer requires a candidate v2 catalogue")
        try:
            schema = json.loads(catalogue_schema_path.read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(schema, format_checker=FormatChecker()).validate(catalogue)
        except (OSError, json.JSONDecodeError, SchemaError, ValidationError, TypeError, ValueError) as exc:
            raise MemorySchemaError(f"candidate catalogue failed validation: {type(exc).__name__}") from None
        generation = catalogue.get("generation")
        if type(generation) is not int or generation < 0:
            raise MemoryStoreError("candidate catalogue generation is invalid")
        if read(head, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH) is not None:
            raise MemoryStoreError("v3 payload append cannot advance a candidate with a facet-assignment lineage sidecar")

        writer = _open_v3_writer(store, head, catalogue)
        chunks_to_write: dict[str, bytes] = {}
        descriptors_to_write: dict[str, bytes] = {}
        location_refs: list[tuple[str, str, str]] = []
        if manifest is not None:
            chunk_values: dict[str, bytes] = {}
            for part in manifest.parts:
                supplied_chunk = extras.get(part.path)
                existing_chunk = read(head, part.path)
                if existing_chunk is not None and supplied_chunk is not None and existing_chunk != supplied_chunk:
                    raise MemoryStoreError("content-addressed payload chunk path collision")
                chunk = supplied_chunk if supplied_chunk is not None else existing_chunk
                if chunk is None:
                    raise MemoryStoreError("payload manifest references a missing chunk at the exact commit")
                chunk_values[part.path] = chunk
                if existing_chunk is None:
                    chunks_to_write[part.path] = chunk
                try:
                    descriptor = build_payload_chunk_location_object(manifest.namespace, part.sha256, part.path_scheme)
                except PayloadChunkLocationObjectError as exc:
                    raise MemoryStoreError(f"payload location descriptor is invalid: {exc}") from None
                indexed_descriptor = writer.payload_location_descriptor_sha256(manifest.namespace, part.sha256)
                if indexed_descriptor is not None and indexed_descriptor != descriptor.sha256:
                    raise MemoryStoreError("v3 payload chunk is already bound to a different immutable location")
                raw_descriptor = read(head, descriptor.path)
                if raw_descriptor is not None:
                    try:
                        parse_payload_chunk_location_object(
                            raw_descriptor, expected_object_sha256=descriptor.sha256,
                            namespace=manifest.namespace, chunk_sha256=part.sha256,
                        )
                    except PayloadChunkLocationObjectError:
                        raise MemoryStoreError("payload location descriptor is corrupt at the exact commit") from None
                    if raw_descriptor != descriptor.raw:
                        raise MemoryStoreError("content-addressed payload location descriptor collision")
                elif indexed_descriptor is not None:
                    raise MemoryStoreError("v3 index references a missing immutable payload location descriptor")
                else:
                    descriptors_to_write[descriptor.path] = descriptor.raw
                location_refs.append((manifest.namespace, part.sha256, descriptor.sha256))
            try:
                verified = verify_payload_chunk_manifest(manifest, read_part=lambda part: chunk_values.get(part.path))
            except PayloadChunkManifestError as exc:
                raise MemoryStoreError(f"payload manifest integrity verification failed: {exc}") from None
            if verified.byte_size != manifest.byte_size or verified.sha256 != manifest.sha256:
                raise MemoryStoreError("payload manifest aggregate digest/size verification failed")

        families = {"knowledge_records", "interaction_records", "facet_assignments", "computation_artifacts"}
        indexes = catalogue.get("catalogue_indexes")
        if not isinstance(indexes, Mapping) or set(indexes) != families:
            raise MemoryStoreError("candidate catalogue index roots are malformed")
        pointer = indexes.get(catalogue_key)
        if not isinstance(pointer, Mapping) or set(pointer) != {"count", "path", "sha256"}:
            raise MemoryStoreError(f"candidate catalogue pointer for {catalogue_key} is malformed")
        old_root_sha, old_root_count, old_root_path = pointer.get("sha256"), pointer.get("count"), pointer.get("path")
        expected_path = (
            f"{MEMORY_ROOT}catalogue/index-roots/{catalogue_key}/sha256/{old_root_sha.split(':', 1)[1]}.json"
            if _sha256_ref(old_root_sha) else None
        )
        if (
            not _sha256_ref(old_root_sha) or type(old_root_count) is not int
            or old_root_count < 0 or old_root_path != expected_path
        ):
            raise MemoryStoreError(f"candidate catalogue pointer for {catalogue_key} is invalid")
        old_root_raw = read(head, old_root_path)
        if old_root_raw is None or content_digest(old_root_raw) != old_root_sha:
            raise MemoryStoreError("candidate catalogue index root is missing or corrupt")

        try:
            cat_pair = CatalogueIndexPair.from_root_descriptor(
                store.port, head, old_root_raw,
                read_path_streaming=callable(getattr(store.port, "read_file_streaming", None)),
            )
            if cat_pair.ordered.root.count != old_root_count:
                raise MemoryStoreError("candidate catalogue root count mismatch")
            prior_sha = writer.event_digest_for_id(event_id)
            if prior_sha is not None:
                prior_raw = read(head, event_record_path(prior_sha))
                if not isinstance(prior_raw, bytes) or content_digest(prior_raw) != prior_sha:
                    raise MemoryStoreError("idempotent v3 event record is missing or corrupt")
                prior = store._json_object(prior_raw, "existing v3 event")
                seq = prior.get("sequence")
                if (
                    canonical_json_bytes(prior) != prior_raw
                    or prior.get("format") != "sfra.memory.event.v1"
                    or type(prior.get("schema_version")) is not int or prior["schema_version"] != 1
                    or prior.get("event_id") != event_id or type(seq) is not int or seq < 1
                    or prior.get("payload_sha256") != object_sha
                    or prior.get("event_type") != event_type or prior.get("created_at") != created_at
                    or prior.get("actor") != {"actor_type": actor_type, "actor_id": actor_id}
                    or prior.get("target") != {"target_type": target_type, "target_id": logical_id}
                    or prior.get("metadata") != {"record_kind": record_kind}
                ):
                    raise IdempotencyConflict("event_id already belongs to different payload or event metadata")
                writer.verify_event(event_id, prior_sha, seq)
                if writer.append_event(event_id, prior_sha, chunk_locations=location_refs):
                    raise MemoryStoreError("existing event ID did not resolve to an exact v3 replay")
                if read(head, object_path) != object_raw or read(head, event_payload_object_path(object_sha)) != object_raw:
                    raise MemoryStoreError("idempotent event points to missing or inconsistent payload object")
                return AppendResult(
                    branch=MEMORY_BRANCH, commit_sha=head, logical_id=logical_id,
                    object_sha256=object_sha, object_path=object_path,
                    event_id=event_id, event_sha256=prior_sha, sequence=seq, idempotent_replay=True,
                )

            sequence = writer.event_count + 1
            previous_sha = writer.event_digest_at_sequence(writer.event_count) if writer.event_count else None
            event = {
                "format": "sfra.memory.event.v1", "schema_version": 1,
                "event_id": event_id, "sequence": sequence, "event_type": event_type,
                "created_at": created_at,
                "actor": {"actor_type": actor_type, "actor_id": actor_id},
                "target": {"target_type": target_type, "target_id": logical_id},
                "payload_sha256": object_sha, "previous_event_sha256": previous_sha,
                "metadata": {"record_kind": record_kind},
            }
            event_raw = canonical_json_bytes(event)
            event_sha = content_digest(event_raw)
            if not writer.append_event(event_id, event_sha, chunk_locations=location_refs):
                raise MemoryStoreError("new v3 event unexpectedly resolved as replay")

            cat_changed = cat_pair.append(object_sha)
            new_cat_root_raw = cat_pair.root_descriptor() if cat_changed else old_root_raw
            if cat_changed:
                new_cat_root_sha = content_digest(new_cat_root_raw)
                new_cat_root_path = (
                    f"{MEMORY_ROOT}catalogue/index-roots/{catalogue_key}/sha256/{new_cat_root_sha.split(':', 1)[1]}.json"
                )
                pointer_update = {"path": new_cat_root_path, "sha256": new_cat_root_sha, "count": old_root_count + 1}
            else:
                new_cat_root_path, pointer_update = old_root_path, dict(pointer)

            v3_root_raw = writer.root_descriptor()
            v3_root_sha = content_digest(v3_root_raw)
            root_value = json.loads(v3_root_raw.decode("utf-8", errors="strict"))
            if (
                root_value.get("format") != EVENT_LEDGER_V3_FORMAT
                or root_value.get("schema_version") != 3
                or root_value.get("payload_chunk_value") != PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
            ):
                raise MemoryStoreError("v3 writer produced a root with the wrong contract")
            new_head = canonical_json_bytes({
                "event_count": sequence, "event_id_key": event_id_key(event_id),
                "event_sha256": event_sha, "format": "sfra.memory.event-ledger-head.v2",
                "previous_event_sha256": previous_sha,
                "root_path": event_ledger_root_path(v3_root_sha), "root_sha256": v3_root_sha,
                "schema_version": 2, "sequence": sequence,
            })

            catalogue["catalogue_indexes"] = dict(indexes)
            catalogue["catalogue_indexes"][catalogue_key] = pointer_update
            catalogue["generation"] = sequence
            catalogue["event_head"] = {"sequence": sequence, "event_id": event_id, "event_sha256": event_sha}
            catalogue["updated_at"] = created_at

            updates = dict(writer.pending_updates())
            updates.update(descriptors_to_write)
            updates.update(chunks_to_write)
            updates[event_record_path(event_sha)] = event_raw
            updates[event_payload_object_path(object_sha)] = object_raw
            updates[object_path] = object_raw
            if cat_changed:
                updates[new_cat_root_path] = new_cat_root_raw
                for node_path, node_raw in cat_pair.created_node_paths.items():
                    old_node = read(head, node_path)
                    if old_node is not None and old_node != node_raw:
                        raise MemoryStoreError("content-addressed catalogue index node collision")
                    if old_node is None:
                        updates[node_path] = node_raw
            for path, raw in updates.items():
                if not isinstance(path, str) or not isinstance(raw, bytes) or not raw or len(raw) > MAX_BLOB_BYTES:
                    raise MemoryStoreError("v3 Store update set contains an invalid or oversized blob")
                old = read(head, path)
                if old is not None and old != raw:
                    raise MemoryStoreError("content-addressed v3 Store path collision")
            updates[EVENT_LEDGER_HEAD_PATH] = new_head
            updates[catalogue_path] = canonical_json_bytes(catalogue)
            commit_sha = store.port.commit_files(
                updates, expected_head=head,
                message=f"SFRA memory v3: append {record_kind} {logical_id}",
                branch=MEMORY_BRANCH,
            )
            return AppendResult(
                branch=MEMORY_BRANCH, commit_sha=commit_sha, logical_id=logical_id,
                object_sha256=object_sha, object_path=object_path,
                event_id=event_id, event_sha256=event_sha, sequence=sequence, idempotent_replay=False,
            )
        except BranchConflict:
            continue
        except EventLedgerIndexError as exc:
            raise MemoryStoreError(f"candidate v3 EventLedger validation failed: {exc}") from None
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(f"candidate v3 EventLedger planning failed: {exc}") from None
        except CatalogueIndexError as exc:
            raise MemoryStoreError(f"candidate v3 catalogue index validation failed: {exc}") from None
        except PayloadChunkManifestError as exc:
            raise MemoryStoreError(f"candidate v3 payload manifest validation failed: {exc}") from None
        except PayloadChunkLocationObjectError as exc:
            raise MemoryStoreError(f"candidate v3 payload location validation failed: {exc}") from None

    raise BranchConflict("candidate v3 branch changed during each bounded append attempt")
