import hashlib
import json

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    event_id_key,
    event_ledger_root_path,
    event_payload_object_path,
    event_record_path,
)
from sfra_memory.event_ledger_payload_contract import (
    EVENT_LEDGER_V3_FORMAT,
    PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1,
)
from sfra_memory.event_ledger_payload_index import EventLedgerPayloadChunkIndex
from sfra_memory.facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FacetAssignmentLineageIndex,
)
from sfra_memory.payload_chunk_manifest import (
    PayloadChunkManifestPart,
    build_payload_chunk_manifest_v2,
)
from sfra_memory.payload_chunks import FLAT_SHA256_V1, SHA256_PREFIX_2_V1, payload_chunk_path
from sfra_memory.payload_chunk_location_objects import payload_chunk_location_object_path
from sfra_memory.store import MemoryStore, MemoryStoreError, MemorySchemaError
from sfra_memory.github_gitdata import MAX_BLOB_BYTES, BranchConflict, GitHubGitDataPort
from sfra_memory.catalogue_index import CatalogueIndexError, CatalogueIndexPair
from sfra_memory.event_ledger_v3_writer_index import EventLedgerV3IndexWriter, EventLedgerV3WriterError
from sfra_memory.event_ledger_v3_store import _load_v3_writer
from sfra_memory.payload_chunk_location_objects import build_payload_chunk_location_object
from types import SimpleNamespace

from test_store import (
    BRANCH,
    HEAD_1,
    FakeGitDataPort,
    make_v2_fake_port,
    sample_interaction,
    make_candidate_assignment,
    seed_candidate_assignment_environment,
    _install_candidate_knowledge_schema,
    _candidate_entity_record,
    _candidate_relation_record,
)


def _candidate_port(port=None):
    candidate = make_v2_fake_port(port)

    def git_blob_sha(raw: bytes) -> str:
        header = b"blob " + str(len(raw)).encode("ascii") + bytes((0,))
        return hashlib.sha1(header + raw).hexdigest()

    def iter_file_entries(commit_sha, prefix, *, tree_get_budget=None):
        # The candidate V3 Auditor requires immutable file-entry enumeration.
        # This fake represents each entry at the requested exact snapshot.
        for path in candidate.iter_paths(commit_sha, prefix):
            raw = candidate.read_file(commit_sha, path)
            if raw is None:
                raise KeyError(path)
            yield SimpleNamespace(
                commit_sha=commit_sha,
                path=path,
                blob_sha=git_blob_sha(raw),
                size=len(raw),
            )

    def read_blob_entry(entry):
        # Model the real GitHub adapter's exact commit/path/blob identity and
        # declared-size checks before returning the in-memory blob bytes.
        commit_sha = getattr(entry, "commit_sha", None)
        path = getattr(entry, "path", None)
        raw = candidate.read_file(commit_sha, path)
        if (
            raw is None
            or len(raw) != getattr(entry, "size", None)
            or git_blob_sha(raw) != getattr(entry, "blob_sha", None)
        ):
            raise ValueError("synthetic immutable blob entry does not match its exact snapshot")
        return raw

    candidate.iter_file_entries = iter_file_entries
    candidate.read_blob_entry = read_blob_entry

    # Explicit opt-in on an in-memory fake only. The real GitHub port has no
    # such capability for the authoritative sfra-memory branch.
    candidate.candidate_v3_write_enabled = True
    return candidate


def _chunked_interaction(*, decision=False, path_scheme=SHA256_PREFIX_2_V1, content=None):
    record = (
        sample_interaction()
        if content is None
        else sample_interaction(content=content)
    )
    if decision:
        record["entries"][0]["entry_type"] = "decision"
    entries_bytes = canonical_json_bytes(record["entries"])
    split = max(1, len(entries_bytes) // 2)
    chunks = (entries_bytes[:split], entries_bytes[split:])
    parts = []
    additional = {}
    for chunk in chunks:
        if not chunk:
            continue
        digest = content_digest(chunk)
        path = payload_chunk_path("interactions", digest, path_scheme)
        parts.append(
            PayloadChunkManifestPart(
                path=path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=path_scheme,
            )
        )
        additional[path] = chunk
    record["entries"] = []
    record["transcript_payload"] = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type="application/vnd.sfra.interaction-entries+json",
        sha256=content_digest(entries_bytes),
        byte_size=len(entries_bytes),
        parts=parts,
        expected_media_type="application/vnd.sfra.interaction-entries+json",
    )
    return record, additional


def test_v3_writer_tail_digest_accessor_remains_a_property():
    # Store append consumes this value directly; a plain method would serialize
    # the bound method into the EventLedger event envelope instead of a digest.
    assert isinstance(
        EventLedgerV3IndexWriter.__dict__["tail_event_sha256"],
        property,
    )


@pytest.mark.parametrize("event_count", [1, 2])
def test_v3_store_rejects_tail_predecessor_that_disagrees_with_ordered_index(event_count):
    port = _candidate_port()
    store = MemoryStore(port)
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, HEAD_1)
    event_records = []
    wrong_predecessor = content_digest(b"wrong synthetic predecessor")

    for sequence in range(1, event_count + 1):
        event_id = f"synthetic-chain-event-{sequence}"
        previous = None if sequence == 1 and event_count == 2 else wrong_predecessor
        event = {
            "format": "sfra.memory.event.v1",
            "schema_version": 1,
            "event_id": event_id,
            "sequence": sequence,
            "event_type": "interaction_record_added",
            "created_at": "2026-12-11T12:00:00Z",
            "actor": {"actor_type": "user", "actor_id": "synthetic-owner"},
            "target": {"target_type": "interaction", "target_id": f"synthetic-{sequence}"},
            "payload_sha256": content_digest(f"synthetic-payload-{sequence}".encode()),
            "previous_event_sha256": previous,
            "metadata": {"record_kind": "interaction_record"},
        }
        event_bytes = canonical_json_bytes(event)
        event_sha = content_digest(event_bytes)
        assert writer.append_event(event_id, event_sha) is True
        event_records.append((event_sha, event_bytes, event_id))

    root_bytes = writer.root_descriptor()
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    tail_sha, _tail_bytes, tail_id = event_records[-1]
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(port.snapshots[HEAD_1][catalogue_path])
    catalogue["event_head"] = {
        "sequence": event_count,
        "event_id": tail_id,
        "event_sha256": tail_sha,
    }
    ledger_head = {
        "event_count": event_count,
        "event_id_key": event_id_key(tail_id),
        "event_sha256": tail_sha,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": wrong_predecessor,
        "root_path": root_path,
        "root_sha256": root_sha,
        "schema_version": 2,
        "sequence": event_count,
    }
    updates = dict(writer.pending_updates())
    updates[root_path] = root_bytes
    updates[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(ledger_head)
    updates[catalogue_path] = canonical_json_bytes(catalogue)
    for digest, raw, _event_id in event_records:
        updates[event_record_path(digest)] = raw

    corrupted_head = port.commit_files(
        updates,
        expected_head=HEAD_1,
        message="Synthetic internally consistent but broken EventLedger predecessor",
        branch=BRANCH,
    )
    commits_before_attempt = port.commits

    with pytest.raises(
        MemoryStoreError,
        match="tail predecessor does not match the penultimate indexed event",
    ):
        _load_v3_writer(store, corrupted_head, catalogue)

    assert port.commits == commits_before_attempt


def test_v3_writer_penultimate_digest_is_none_for_one_event_and_indexed_for_two():
    port = _candidate_port()
    store = MemoryStore(port)
    record, chunks = _chunked_interaction()
    first = store.append_record_v3(
        **_append_args("penultimate-event-one", record, chunks)
    )
    first_snapshot = port.snapshots[first.commit_sha]
    first_catalogue = json.loads(first_snapshot["memory/v1/catalogue/current.json"])
    first_writer = _load_v3_writer(store, first.commit_sha, first_catalogue)
    assert first_writer.penultimate_event_sha256 is None

    second = store.append_record_v3(
        **_append_args("penultimate-event-two", record, chunks)
    )
    second_snapshot = port.snapshots[second.commit_sha]
    second_catalogue = json.loads(second_snapshot["memory/v1/catalogue/current.json"])
    second_writer = _load_v3_writer(store, second.commit_sha, second_catalogue)
    assert second_writer.penultimate_event_sha256 == first.event_sha256


def _append_args(
    event_id,
    record,
    additional_objects=None,
    *,
    created_at="2026-12-11T12:00:00Z",
):
    return {
        "record": record,
        "record_kind": "interaction_record",
        "event_id": event_id,
        "actor_type": "user",
        "actor_id": "synthetic-owner",
        "created_at": created_at,
        "target_type": "interaction",
        "additional_objects": additional_objects,
    }





def test_v3_store_appends_third_event_using_the_exact_penultimate_digest():
    port = _candidate_port()
    store = MemoryStore(port)
    record, chunks = _chunked_interaction()

    first = store.append_record_v3(
        **_append_args("store-v3-chain-1", record, chunks)
    )
    second = store.append_record_v3(
        **_append_args("store-v3-chain-2", record, chunks)
    )
    third = store.append_record_v3(
        **_append_args("store-v3-chain-3", record, chunks)
    )

    third_snapshot = port.snapshots[third.commit_sha]
    third_head = json.loads(third_snapshot[EVENT_LEDGER_HEAD_PATH])
    third_event = json.loads(
        third_snapshot[event_record_path(third.event_sha256)]
    )

    assert (first.sequence, second.sequence, third.sequence) == (1, 2, 3)
    assert third_head["previous_event_sha256"] == second.event_sha256
    assert third_event["previous_event_sha256"] == second.event_sha256


def test_v3_store_public_append_rejects_mutually_consistent_wrong_tail_predecessor():
    port = _candidate_port()
    base_head = port.head
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, base_head)
    first_event = {
        "format": "sfra.memory.event.v1",
        "schema_version": 1,
        "event_id": "store-v3-corrupt-chain-event-1",
        "sequence": 1,
        "event_type": "interaction_record_added",
        "created_at": "2026-12-11T12:00:00Z",
        "actor": {"actor_type": "user", "actor_id": "synthetic-owner"},
        "target": {"target_type": "interaction", "target_id": "synthetic-1"},
        "payload_sha256": content_digest(b"synthetic payload 1"),
        "previous_event_sha256": None,
        "metadata": {"record_kind": "interaction_record"},
    }
    first_bytes = canonical_json_bytes(first_event)
    first_sha = content_digest(first_bytes)
    assert writer.append_event(first_event["event_id"], first_sha) is True

    # The tail and HEAD agree on this false pointer. The ordered root keeps
    # the independently verifiable first-event digest at event_count - 2.
    wrong_predecessor = content_digest(b"not the previous event")
    assert wrong_predecessor != first_sha
    tail_event = {
        "format": "sfra.memory.event.v1",
        "schema_version": 1,
        "event_id": "store-v3-corrupt-chain-event-2",
        "sequence": 2,
        "event_type": "interaction_record_added",
        "created_at": "2026-12-11T12:01:00Z",
        "actor": {"actor_type": "user", "actor_id": "synthetic-owner"},
        "target": {"target_type": "interaction", "target_id": "synthetic-2"},
        "payload_sha256": content_digest(b"synthetic payload 2"),
        "previous_event_sha256": wrong_predecessor,
        "metadata": {"record_kind": "interaction_record"},
    }
    tail_bytes = canonical_json_bytes(tail_event)
    tail_sha = content_digest(tail_bytes)
    assert writer.append_event(tail_event["event_id"], tail_sha) is True

    root_bytes = writer.root_descriptor()
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    updates = dict(writer.pending_updates())
    updates[root_path] = root_bytes
    updates[event_record_path(first_sha)] = first_bytes
    updates[event_record_path(tail_sha)] = tail_bytes
    updates[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "event_count": 2,
        "event_id_key": event_id_key(tail_event["event_id"]),
        "event_sha256": tail_sha,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": wrong_predecessor,
        "root_path": root_path,
        "root_sha256": root_sha,
        "schema_version": 2,
        "sequence": 2,
    })

    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(port.read_file(base_head, catalogue_path))
    catalogue["generation"] = 2
    catalogue["event_head"] = {
        "sequence": 2,
        "event_id": tail_event["event_id"],
        "event_sha256": tail_sha,
    }
    catalogue["updated_at"] = tail_event["created_at"]
    updates[catalogue_path] = canonical_json_bytes(catalogue)

    corrupted_head = port.commit_files(
        updates,
        expected_head=base_head,
        message="Synthetic internally consistent but broken EventLedger predecessor",
        branch=BRANCH,
    )
    store = MemoryStore(port)
    record, chunks = _chunked_interaction()
    snapshot_count = len(port.snapshots)

    with pytest.raises(
        MemoryStoreError,
        match="tail predecessor does not match the penultimate indexed event",
    ):
        store.append_record_v3(
            **_append_args("store-v3-must-reject-corrupt-predecessor", record, chunks)
        )

    assert port.head == corrupted_head
    assert len(port.snapshots) == snapshot_count


def test_v3_store_bootstraps_and_commits_object_chunks_descriptors_and_four_roots_atomically():
    port = _candidate_port()
    record, chunks = _chunked_interaction()

    result = MemoryStore(port).append_record_v3(
        **_append_args("store-v3-interaction-1", record, chunks)
    )

    assert result.sequence == 1
    assert result.idempotent_replay is False
    assert len(port.snapshots) == 2
    snapshot = port.snapshots[result.commit_sha]
    assert result.object_path in snapshot
    assert result.object_path == (
        f"memory/v1/objects/sha256/{result.object_sha256.split(':', 1)[1]}.json"
    )
    assert event_record_path(result.event_sha256) in snapshot
    assert event_payload_object_path(result.object_sha256) in snapshot
    assert EVENT_LEDGER_HEAD_PATH in snapshot
    assert all(path in snapshot for path in chunks)

    head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    root_bytes = snapshot[head["root_path"]]
    root = json.loads(root_bytes)
    assert root["format"] == EVENT_LEDGER_V3_FORMAT
    assert root["schema_version"] == 3
    assert root["payload_chunk_value"] == PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
    assert root["event_count"] == 1
    assert root["payload_chunk_count"] == len(chunks)

    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        result.commit_sha,
        root_bytes,
    )
    for part in json.loads(snapshot[result.object_path])["transcript_payload"]["parts"]:
        location = index.resolve("interactions", part["sha256"])
        assert location is not None
        assert location.path == part["path"]
        assert location.path_scheme == SHA256_PREFIX_2_V1
        assert location.schema_version == 3
        assert snapshot[location.path] == chunks[location.path]
        assert location.location_descriptor_sha256 is not None
        descriptor_path = payload_chunk_location_object_path(
            location.location_descriptor_sha256
        )
        assert descriptor_path in snapshot
        assert content_digest(snapshot[descriptor_path]) == location.location_descriptor_sha256

    catalogue = json.loads(snapshot["memory/v1/catalogue/current.json"])
    assert catalogue["format"] == "sfra.memory.catalogue.v2"
    assert catalogue["generation"] == 1
    assert catalogue["event_head"] == {
        "sequence": 1,
        "event_id": "store-v3-interaction-1",
        "event_sha256": result.event_sha256,
    }


def test_v3_store_reuses_exact_chunk_locations_and_replays_without_another_commit():
    port = _candidate_port()
    store = MemoryStore(port)
    record, chunks = _chunked_interaction()

    first_args = _append_args("store-v3-interaction-1", record, chunks)
    first = store.append_record_v3(**first_args)
    first_replay = store.append_record_v3(**first_args)

    assert first_replay.idempotent_replay is True
    assert first_replay.commit_sha == first.commit_sha
    assert len(port.snapshots) == 2

    # A distinct event may also retry the same original manifest/chunk objects.
    # Already-indexed bytes are accepted only when they exactly match the pinned commit.
    second_args = _append_args("store-v3-interaction-2", record, chunks)
    second = store.append_record_v3(**second_args)

    assert second.sequence == 2
    assert second.idempotent_replay is False
    assert len(port.snapshots) == 3
    second_snapshot = port.snapshots[second.commit_sha]
    second_head = json.loads(second_snapshot[EVENT_LEDGER_HEAD_PATH])
    second_root = json.loads(second_snapshot[second_head["root_path"]])
    assert second_root["event_count"] == 2
    assert second_root["payload_chunk_count"] == len(chunks)
    assert all(path in second_snapshot for path in chunks)

    replay = store.append_record_v3(**second_args)
    assert replay.idempotent_replay is True
    assert replay.commit_sha == second.commit_sha
    assert replay.event_sha256 == second.event_sha256
    assert len(port.snapshots) == 3
    assert first.commit_sha != second.commit_sha


def test_v3_store_replans_against_the_new_exact_head_after_fast_forward_conflict():
    class AdvanceHeadOncePort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.advance_once = True
            self.commit_expected_heads = []

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_expected_heads.append(expected_head)
            if self.advance_once:
                self.advance_once = False
                super().commit_files(
                    {"memory/v1/synthetic-tests/race-marker.txt": b"concurrent synthetic commit"},
                    expected_head=self.head,
                    message="Synthetic competing expected-head update",
                    branch=branch,
                )
                raise BranchConflict("synthetic fast-forward race")
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = _candidate_port(AdvanceHeadOncePort())
    record, chunks = _chunked_interaction()
    result = MemoryStore(port).append_record_v3(
        **_append_args("store-v3-race-retry", record, chunks)
    )

    assert result.sequence == 1
    assert len(port.snapshots) == 3
    assert port.commit_expected_heads == [HEAD_1, "0" * 39 + "1"]
    assert "memory/v1/synthetic-tests/race-marker.txt" in port.snapshots[result.commit_sha]
    assert json.loads(port.snapshots[result.commit_sha][EVENT_LEDGER_HEAD_PATH])["event_count"] == 1


def test_v3_store_rejects_a_populated_v2_event_ledger_without_migration():
    port = _candidate_port()
    store = MemoryStore(port)
    first = store.append_record_v2(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="v2-before-v3",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-11T11:00:00Z",
        target_type="interaction",
    )
    before = port.head
    record, chunks = _chunked_interaction()

    with pytest.raises(MemoryStoreError, match="v2 migration is not implicit"):
        store.append_record_v3(
            **_append_args("v3-must-not-migrate", record, chunks)
        )

    assert port.head == before == first.commit_sha
    assert len(port.snapshots) == 2

def test_v3_store_appends_artifact_payload_with_sharded_location_descriptors():
    port = _candidate_port()
    payload_bytes = b"candidate-only artifact payload for v3 exact-location storage"
    split = 24
    chunks = (payload_bytes[:split], payload_bytes[split:])
    parts = []
    additional = {}
    for chunk in chunks:
        digest = content_digest(chunk)
        path = payload_chunk_path("artifacts", digest, SHA256_PREFIX_2_V1)
        parts.append(
            PayloadChunkManifestPart(
                path=path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=SHA256_PREFIX_2_V1,
            )
        )
        additional[path] = chunk
    manifest = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=content_digest(payload_bytes),
        byte_size=len(payload_bytes),
        parts=parts,
    )
    record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": "2026-12-11T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "synthetic/",
        },
        "producer": {
            "component": "store-v3-test",
            "version": "1.0",
            "schema_version": 1,
        },
        "payload": manifest,
    }

    result = MemoryStore(port).append_record_v3(
        record,
        record_kind="computation_artifact",
        event_id="store-v3-artifact-1",
        actor_type="system",
        actor_id="synthetic-test",
        created_at="2026-12-11T12:00:00Z",
        target_type="artifact",
        additional_objects=additional,
    )

    snapshot = port.snapshots[result.commit_sha]
    stored = json.loads(snapshot[result.object_path])
    assert b"".join(snapshot[part["path"]] for part in stored["payload"]["parts"]) == payload_bytes
    head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    root_bytes = snapshot[head["root_path"]]
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(port, result.commit_sha, root_bytes)
    for part in stored["payload"]["parts"]:
        resolved = index.resolve("artifacts", part["sha256"])
        assert resolved is not None
        assert resolved.path == part["path"]
        assert resolved.path_scheme == SHA256_PREFIX_2_V1

def test_v3_store_rejects_unmarked_real_github_port_before_any_branch_read(monkeypatch):
    port = GitHubGitDataPort("yeatu/obsidianGP", "synthetic-placeholder-token")
    reads = []

    def forbidden_branch_read(branch):
        reads.append(branch)
        pytest.fail("v3 writer must reject the authoritative GitHub port before branch access")

    monkeypatch.setattr(port, "branch_head", forbidden_branch_read)
    # Even an accidental opt-in flag cannot override the concrete production adapter guard.
    port.candidate_v3_write_enabled = True
    record, chunks = _chunked_interaction()

    with pytest.raises(MemoryStoreError, match="GitHubGitDataPort"):
        MemoryStore(port).append_record_v3(
            **_append_args("store-v3-no-production-port", record, chunks)
        )

    assert reads == []


def test_v3_store_rejects_new_flat_chunk_paths():
    port = _candidate_port()
    record, chunks = _chunked_interaction(path_scheme=FLAT_SHA256_V1)

    with pytest.raises(MemoryStoreError, match="new v3 payload chunks must use sha256-prefix-2-v1"):
        MemoryStore(port).append_record_v3(
            **_append_args("store-v3-no-new-flat-chunk", record, chunks)
        )

    assert port.head == HEAD_1
    assert len(port.snapshots) == 1


def test_v3_store_streams_large_chunked_interaction_without_full_json_materialization(monkeypatch) -> None:
    from sfra_memory import event_ledger_v3_store as writer_module

    port = _candidate_port()
    record = sample_interaction(content="")
    entries = [
        {
            "entry_id": f"turn-{index}",
            "entry_type": "decision" if index == 7 else "message",
            "created_at": record["created_at"],
            "speaker_id": "owner",
            "content": f"synthetic transcript entry {index} " + ("x" * 140_000),
            "content_format": "plain_text",
        }
        for index in range(8)
    ]
    transcript_bytes = canonical_json_bytes(entries)
    chunk_size = 480 * 1024
    chunks = tuple(
        transcript_bytes[offset : offset + chunk_size]
        for offset in range(0, len(transcript_bytes), chunk_size)
    )
    parts = []
    additional = {}
    for chunk in chunks:
        digest = content_digest(chunk)
        path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
        parts.append(
            PayloadChunkManifestPart(
                path=path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=SHA256_PREFIX_2_V1,
            )
        )
        additional[path] = chunk
    record["entries"] = []
    record["transcript_payload"] = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type="application/vnd.sfra.interaction-entries+json",
        sha256=content_digest(transcript_bytes),
        byte_size=len(transcript_bytes),
        parts=parts,
        expected_media_type="application/vnd.sfra.interaction-entries+json",
    )

    assert len(parts) == 3
    assert len(transcript_bytes) > 1_000_000
    assert all(1 <= len(chunk) <= chunk_size for chunk in chunks)
    original_loads = writer_module.json.loads

    def guarded_loads(value, *args, **kwargs):
        if isinstance(value, (bytes, bytearray, str)) and len(value) > 64 * 1024:
            raise AssertionError("V3 Store must not materialize the full interaction transcript for classification")
        return original_loads(value, *args, **kwargs)

    monkeypatch.setattr(writer_module.json, "loads", guarded_loads)
    result = MemoryStore(port).append_record_v3(
        **_append_args(
            "store-v3-large-streamed-decision-transcript",
            record,
            additional,
        )
    )

    snapshot = port.snapshots[result.commit_sha]
    event = original_loads(snapshot[event_record_path(result.event_sha256)])
    assert event["event_type"] == "decision_recorded"
    assert all(part.path in snapshot for part in parts)
    assert port.head == result.commit_sha

@pytest.mark.parametrize(
    "transcript_bytes",
    [
        pytest.param(b"[1]", id="non-object-entry"),
        pytest.param(b'[{"z":1,"a":2}]', id="non-canonical-entry"),
        pytest.param(b'[{"entry_type":"decision"},]', id="trailing-comma"),
        pytest.param(b'[{"entry_type":"decision"}]trailing', id="trailing-data"),
        pytest.param(b'[{"entry_type":"decision"', id="incomplete-array"),
        pytest.param(b'[{"entry_type":"decision","content":"\xf0\x9f"}]', id="incomplete-utf8"),
    ],
)
def test_v3_store_rejects_malformed_chunked_interaction_stream_before_commit(transcript_bytes: bytes) -> None:
    record = sample_interaction(content="")
    midpoint = len(transcript_bytes) // 2
    chunks = tuple(
        chunk
        for chunk in (transcript_bytes[:midpoint], transcript_bytes[midpoint:])
        if chunk
    )
    parts = []
    additional = {}
    for chunk in chunks:
        digest = content_digest(chunk)
        part_path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
        parts.append(
            PayloadChunkManifestPart(
                path=part_path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=SHA256_PREFIX_2_V1,
            )
        )
        additional[part_path] = chunk

    record["entries"] = []
    record["transcript_payload"] = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type="application/vnd.sfra.interaction-entries+json",
        sha256=content_digest(transcript_bytes),
        byte_size=len(transcript_bytes),
        parts=parts,
        expected_media_type="application/vnd.sfra.interaction-entries+json",
    )

    port = _candidate_port()
    original_head = port.head
    with pytest.raises(
        MemoryStoreError,
        match="chunked interaction transcript is not canonical JSON entries",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "store-v3-malformed-stream-" + content_digest(transcript_bytes).split(":", 1)[1][:12],
                record,
                additional,
            )
        )

    # Parsing and manifest verification must fail before any immutable write.
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1
    assert len(port.snapshots[original_head]) > 0


def test_v3_store_classifies_chunked_decision_transcript_as_decision_event():
    port = _candidate_port()
    record, chunks = _chunked_interaction(decision=True)

    result = MemoryStore(port).append_record_v3(
        **_append_args("store-v3-chunked-decision", record, chunks)
    )
    event = json.loads(port.snapshots[result.commit_sha][event_record_path(result.event_sha256)])

    assert event["event_type"] == "decision_recorded"


def test_v3_payload_preparation_allows_exact_indexed_flat_chunk_reuse():
    record, chunks = _chunked_interaction(path_scheme=FLAT_SHA256_V1)
    descriptors = {}
    for part in record["transcript_payload"]["parts"]:
        descriptor = build_payload_chunk_location_object("interactions", part["sha256"], FLAT_SHA256_V1)
        descriptors[part["sha256"]] = descriptor
    files = {}
    for part in record["transcript_payload"]["parts"]:
        descriptor = descriptors[part["sha256"]]
        files[descriptor.path] = descriptor.raw
        files[part["path"]] = chunks[part["path"]]

    class ExactReadPort:
        def read_file_streaming(self, commit_sha, path):
            assert commit_sha == HEAD_1
            return files.get(path)

    class IndexedWriter:
        def location_descriptor_sha256(self, namespace, digest):
            assert namespace == "interactions"
            return descriptors[digest].sha256

    from sfra_memory.event_ledger_v3_store import _prepare_payload

    prepared = _prepare_payload(SimpleNamespace(port=ExactReadPort()), HEAD_1, IndexedWriter(),
                                "interaction_record", record, None)

    assert prepared.manifest is not None
    assert prepared.has_decisions is False
    assert {ref.chunk_sha256 for ref in prepared.location_refs} == set(descriptors)
    assert prepared.updates == {}


def test_v3_writer_normalizes_catalogue_index_preflight_read_errors(monkeypatch):
    port = _candidate_port()
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, HEAD_1)

    def fail_lookup(_key):
        raise CatalogueIndexError("synthetic payload map read failure")

    monkeypatch.setattr(writer._pair.payload_chunks, "get", fail_lookup)

    with pytest.raises(EventLedgerV3WriterError, match="payload location index lookup failed"):
        writer.append_event(
            "v3-index-preflight-read-failure",
            content_digest(b"v3-index-preflight-read-failure"),
            chunk_locations=[("interactions", content_digest(b"chunk"), content_digest(b"descriptor"))],
        )


@pytest.mark.parametrize("failure_point", ["append", "root_descriptor"])
def test_v3_store_normalizes_catalogue_index_write_errors(monkeypatch, failure_point):
    port = _candidate_port()
    record, chunks = _chunked_interaction()

    def fail(*_args, **_kwargs):
        raise CatalogueIndexError(f"synthetic catalogue {failure_point} failure")

    if failure_point == "append":
        monkeypatch.setattr(CatalogueIndexPair, "append", fail)
    else:
        monkeypatch.setattr(CatalogueIndexPair, "root_descriptor", fail)

    with pytest.raises(MemoryStoreError, match="candidate v3 catalogue index append/serialization failed"):
        MemoryStore(port).append_record_v3(
            **_append_args(f"store-v3-catalogue-{failure_point}-failure", record, chunks)
        )

    assert port.head == HEAD_1
    assert len(port.snapshots) == 1

def test_v3_store_rejects_non_identical_retry_bytes_for_an_indexed_chunk():
    port = _candidate_port()
    store = MemoryStore(port)
    record, chunks = _chunked_interaction()
    first_args = _append_args("store-v3-original-bytes", record, chunks)
    first = store.append_record_v3(**first_args)
    tampered = dict(chunks)
    first_path = next(iter(tampered))
    tampered[first_path] = b"tampered content at the same immutable path"

    with pytest.raises(
        MemoryStoreError,
        match="additional payload bytes conflict with the immutable indexed chunk",
    ):
        store.append_record_v3(
            **_append_args("store-v3-tampered-retry", record, tampered)
        )

    assert port.head == first.commit_sha
    assert len(port.snapshots) == 2

@pytest.mark.parametrize(
    "failure_point",
    ["location_descriptor_sha256", "event_digest_for_id", "tail_event_sha256", "root_descriptor", "pending_updates"],
)


def test_v3_store_normalizes_writer_adapter_errors(monkeypatch, failure_point):
    port = _candidate_port()
    store = MemoryStore(port)
    record, chunks = _chunked_interaction()
    first = store.append_record_v3(
        **_append_args("store-v3-writer-error-seed", record, chunks)
    )

    def fail(*_args, **_kwargs):
        raise EventLedgerV3WriterError(f"synthetic {failure_point} failure")

    monkeypatch.setattr(EventLedgerV3IndexWriter, failure_point, fail)

    with pytest.raises(MemoryStoreError, match="candidate v3"):
        store.append_record_v3(
            **_append_args(f"store-v3-writer-error-{failure_point}", record, chunks)
        )

    assert port.head == first.commit_sha
    assert len(port.snapshots) == 2


def test_v3_artifact_store_reader_and_public_auditor_share_exact_commit() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()

    # Three immutable chunks exercise both the descriptor map and the physical
    # artifact namespace. The source SHA is a non-resolving synthetic identity;
    # the scope string is metadata required by the candidate Auditor, not a
    # request to read any source files.
    payload_bytes = bytes(index % 251 for index in range(1_000_000))
    chunk_size = 480 * 1024
    chunks = tuple(
        payload_bytes[offset : offset + chunk_size]
        for offset in range(0, len(payload_bytes), chunk_size)
    )
    parts = []
    additional = {}
    for chunk in chunks:
        digest = content_digest(chunk)
        path = payload_chunk_path("artifacts", digest, SHA256_PREFIX_2_V1)
        parts.append(
            PayloadChunkManifestPart(
                path=path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=SHA256_PREFIX_2_V1,
            )
        )
        additional[path] = chunk
    manifest = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=content_digest(payload_bytes),
        byte_size=len(payload_bytes),
        parts=parts,
    )
    created_at = "2026-12-12T12:00:00Z"
    record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": created_at,
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {
            "component": "store-v3-round-trip-test",
            "version": "1.0",
            "schema_version": 1,
        },
        "payload": manifest,
    }

    store = MemoryStore(port)
    appended = store.append_record_v3(
        record,
        record_kind="computation_artifact",
        event_id="store-v3-artifact-reader-auditor-round-trip",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=created_at,
        target_type="artifact",
        additional_objects=additional,
    )

    snapshot = port.snapshots[appended.commit_sha]
    persisted = json.loads(snapshot[appended.object_path])
    persisted_parts = persisted["payload"]["parts"]
    assert len(persisted_parts) == 3
    assert [part["path"] for part in persisted_parts] == [
        part.path for part in parts
    ]
    assert all(part["path"] in snapshot for part in persisted_parts)
    assert all(
        snapshot[part["path"]] == chunk
        for part, chunk in zip(persisted_parts, chunks, strict=True)
    )

    # Append an InteractionRecord through the same V3 Store after the artifact.
    # Both families now share one exact EventLedger root and payload-location map.
    interaction_record, interaction_chunks = _chunked_interaction()
    interaction_parts = interaction_record["transcript_payload"]["parts"]
    appended_interaction = store.append_record_v3(
        **_append_args(
            "store-v3-mixed-family-reader-auditor-interaction",
            interaction_record,
            interaction_chunks,
        )
    )
    assert appended_interaction.sequence == 2
    assert appended_interaction.commit_sha != appended.commit_sha

    # Candidate-v2 catalogue references are read through the bounded page
    # API. Payload bytes remain a separately verified exact-object read.
    reader = MemoryReader(port)
    artifact_page = reader.read_catalogue_page(
        "computation_artifacts",
        limit=10,
        commit_sha=appended_interaction.commit_sha,
    )
    assert artifact_page["memory_commit_sha"] == appended_interaction.commit_sha
    assert artifact_page["catalogue_format"] == "sfra.memory.catalogue.v2"
    assert artifact_page["family"] == "computation_artifacts"
    assert artifact_page["next_cursor"] is None
    assert len(artifact_page["items"]) == 1
    queried_artifact_sha = artifact_page["items"][0]
    assert queried_artifact_sha == appended.object_sha256
    restored = reader.load_artifact_payload(
        queried_artifact_sha,
        commit_sha=appended_interaction.commit_sha,
    )
    assert restored == payload_bytes
    assert content_digest(restored) == persisted["payload"]["sha256"]
    restored_entries = reader.load_interaction_transcript(
        appended_interaction.object_sha256,
        commit_sha=appended_interaction.commit_sha,
    )
    expected_entries = json.loads(
        b"".join(interaction_chunks[part["path"]] for part in interaction_parts).decode("utf-8")
    )
    assert restored_entries == expected_entries

    # Public Auditor independently reconciles both EventRecords, both payload
    # namespaces, all immutable location descriptors, and catalogue membership.
    audited = audit_event_ledger_stream(
        port,
        appended_interaction.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.commit_sha == appended_interaction.commit_sha
    total_payload_chunks = len(parts) + len(interaction_parts)
    assert audited.event_count == audited.verified_event_count == 2
    assert audited.event_record_file_count == 2
    assert audited.orphan_event_record_count == 0
    assert audited.payload_chunks_verified == total_payload_chunks
    assert audited.payload_chunk_file_count == total_payload_chunks
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.audit_report is not None
    payload_counters = audited.audit_report["phase_counters"]["orphan_payload_chunks"]
    assert payload_counters["location_reference_count"] == total_payload_chunks
    assert payload_counters["location_descriptor_file_count"] == total_payload_chunks
    assert payload_counters["payload_chunk_file_count"] == total_payload_chunks
    assert audited.catalogue_object_files_verified == 2
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 1,
    }



def test_v3_interaction_store_reader_auditor_share_exact_commit() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    record, chunks = _chunked_interaction(
        content="synthetic v3 transcript " + ("x" * 1_000_000),
    )
    manifest_parts = record["transcript_payload"]["parts"]
    assert len(manifest_parts) == 2
    assert all(len(chunk) <= MAX_BLOB_BYTES for chunk in chunks.values())
    assert sum(len(chunk) for chunk in chunks.values()) > 1_000_000
    expected_entries = json.loads(
        b"".join(chunks[part["path"]] for part in manifest_parts).decode("utf-8")
    )

    appended = MemoryStore(port).append_record_v3(
        **_append_args(
            "store-v3-interaction-reader-auditor-round-trip",
            record,
            chunks,
        )
    )

    snapshot = port.snapshots[appended.commit_sha]
    persisted = json.loads(snapshot[appended.object_path])
    persisted_manifest = persisted["transcript_payload"]
    assert persisted["entries"] == []
    assert len(persisted_manifest["parts"]) == len(manifest_parts)
    assert all(part["path"] in snapshot for part in persisted_manifest["parts"])
    assert all(
        snapshot[part["path"]] == chunks[part["path"]]
        for part in persisted_manifest["parts"]
    )

    restored = MemoryReader(port).load_interaction_transcript(
        appended.object_sha256,
        commit_sha=appended.commit_sha,
    )
    assert restored == expected_entries

    audited = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.commit_sha == appended.commit_sha
    assert audited.event_count == audited.verified_event_count == 1
    assert audited.event_record_file_count == 1
    assert audited.orphan_event_record_count == 0
    assert audited.payload_chunks_verified == len(manifest_parts)
    assert audited.payload_chunk_file_count == len(manifest_parts)
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.audit_report is not None
    payload_counters = audited.audit_report["phase_counters"]["orphan_payload_chunks"]
    assert payload_counters["location_reference_count"] == len(manifest_parts)
    assert payload_counters["location_descriptor_file_count"] == len(manifest_parts)
    assert payload_counters["payload_chunk_file_count"] == len(manifest_parts)
    assert audited.catalogue_object_files_verified == 1
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }

def test_v3_candidate_payload_partitioner_is_minimal_across_every_part_transition() -> None:
    from sfra_memory.store import (
        _ARTIFACT_CHUNK_BYTES,
        _MAX_ARTIFACT_BYTES,
        _candidate_v3_chunk_lengths,
    )

    target = _ARTIFACT_CHUNK_BYTES - 1024

    def capacity(part_count: int) -> int:
        return part_count * target - (part_count * (part_count - 1) // 2)

    checked_transitions = 0
    for expected_parts in range(1, 44):
        first_size = 1 if expected_parts == 1 else capacity(expected_parts - 1) + 1
        last_size = min(_MAX_ARTIFACT_BYTES, capacity(expected_parts))
        if first_size > last_size:
            continue

        for total_bytes in {first_size, last_size}:
            lengths = _candidate_v3_chunk_lengths(total_bytes)
            assert len(lengths) == expected_parts
            assert tuple(sorted(lengths)) == lengths
            assert len(set(lengths)) == expected_parts
            assert sum(lengths) == total_bytes
            assert all(1 <= length <= target for length in lengths)
            checked_transitions += 1

    assert checked_transitions >= 80
    assert len(_candidate_v3_chunk_lengths(_MAX_ARTIFACT_BYTES)) == 43


@pytest.mark.parametrize(
    "total_bytes",
    [True, 0, -1, 1.5, "1", None],
)
def test_v3_candidate_payload_partitioner_rejects_invalid_total_sizes(total_bytes) -> None:
    from sfra_memory.store import MemoryStoreError, _candidate_v3_chunk_lengths

    with pytest.raises(MemoryStoreError, match="configured total limit"):
        _candidate_v3_chunk_lengths(total_bytes)


def test_v3_high_level_interaction_rejects_non_object_entry_before_commit() -> None:
    port = _candidate_port()
    before = port.head
    invalid = sample_interaction()
    invalid["entries"] = ["not an interaction entry object"]

    with pytest.raises(ValueError, match="entries must contain objects"):
        MemoryStore(port).append_interaction_record_v3(
            invalid,
            event_id="store-v3-high-level-invalid-entry",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=invalid["created_at"],
        )

    assert port.head == before
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_high_level_chunked_decision_interaction_preserves_event_classification() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    interaction = sample_interaction(content="large synthetic decision " + ("d" * 600_000))
    interaction["entries"][0]["entry_type"] = "decision"
    expected_entries = interaction["entries"]

    appended = MemoryStore(port).append_interaction_record_v3(
        interaction,
        event_id="store-v3-high-level-chunked-decision",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=interaction["created_at"],
    )

    snapshot = port.snapshots[appended.commit_sha]
    persisted = json.loads(snapshot[appended.object_path])
    assert persisted["entries"] == []
    assert len(persisted["transcript_payload"]["parts"]) == 2

    event = json.loads(snapshot[event_record_path(appended.event_sha256)])
    assert event["event_type"] == "decision_recorded"
    assert event["sequence"] == 1

    restored = MemoryReader(port).load_interaction_transcript(
        appended.object_sha256,
        commit_sha=appended.commit_sha,
    )
    assert restored == expected_entries

    audited = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 1
    assert audited.payload_chunks_verified == 2
    assert audited.payload_chunk_file_count == 2
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.catalogue_object_files_verified == 1
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v3_store_high_level_interaction_and_artifact_helpers_round_trip_atomically() -> None:
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    store = MemoryStore(port)
    source_commit = "a" * 40
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-09T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": source_commit,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }

    # Repeated-byte payloads prove that the high-level builder creates unique
    # digest/length parts without relying on random or compressible fixture data.
    artifact_payload = b"x" * 1_000_000
    appended_artifact = store.append_artifact_payload_v3(
        artifact,
        artifact_payload,
        event_id="store-v3-high-level-artifact-payload",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=artifact["created_at"],
    )
    persisted_artifact = json.loads(
        port.read_file(appended_artifact.commit_sha, appended_artifact.object_path)
    )
    artifact_parts = persisted_artifact["payload"]["parts"]
    assert len(artifact_parts) == 3
    assert len({part["sha256"] for part in artifact_parts}) == 3
    assert len({part["byte_size"] for part in artifact_parts}) == 3
    assert all(part["path_scheme"] == SHA256_PREFIX_2_V1 for part in artifact_parts)
    assert all(1 <= part["byte_size"] <= 480 * 1024 for part in artifact_parts)

    interaction = sample_interaction(content="y" * 1_000_000)
    expected_entries = interaction["entries"]
    appended_interaction = store.append_interaction_record_v3(
        interaction,
        event_id="store-v3-high-level-interaction-transcript",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=interaction["created_at"],
    )
    persisted_interaction = json.loads(
        port.read_file(appended_interaction.commit_sha, appended_interaction.object_path)
    )
    interaction_parts = persisted_interaction["transcript_payload"]["parts"]
    assert persisted_interaction["entries"] == []
    assert len(interaction_parts) == 3
    assert len({part["sha256"] for part in interaction_parts}) == 3
    assert len({part["byte_size"] for part in interaction_parts}) == 3
    assert all(part["path_scheme"] == SHA256_PREFIX_2_V1 for part in interaction_parts)

    inline_interaction = sample_interaction(content="small inline transcript")
    appended_inline = store.append_interaction_record_v3(
        inline_interaction,
        event_id="store-v3-high-level-inline-interaction",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=inline_interaction["created_at"],
    )
    persisted_inline = json.loads(
        port.read_file(appended_inline.commit_sha, appended_inline.object_path)
    )
    assert persisted_inline["entries"] == inline_interaction["entries"]
    assert "transcript_payload" not in persisted_inline

    final_commit = appended_inline.commit_sha
    reader = MemoryReader(port)
    assert reader.load_artifact_payload(
        appended_artifact.object_sha256,
        commit_sha=final_commit,
    ) == artifact_payload
    assert reader.load_interaction_transcript(
        appended_interaction.object_sha256,
        commit_sha=final_commit,
    ) == expected_entries
    assert reader.load_interaction_transcript(
        appended_inline.object_sha256,
        commit_sha=final_commit,
    ) == inline_interaction["entries"]

    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        final_commit,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    expected_payload_parts = len(artifact_parts) + len(interaction_parts)
    assert audited.complete is True
    assert audited.commit_sha == final_commit
    assert audited.event_count == audited.verified_event_count == 3
    assert audited.event_record_file_count == 3
    assert audited.orphan_event_record_count == 0
    assert audited.payload_chunks_verified == expected_payload_parts
    assert audited.payload_chunk_file_count == expected_payload_parts
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.audit_report is not None
    payload_counters = audited.audit_report["phase_counters"]["orphan_payload_chunks"]
    assert payload_counters["location_reference_count"] == expected_payload_parts
    assert payload_counters["location_descriptor_file_count"] == expected_payload_parts
    assert payload_counters["payload_chunk_file_count"] == expected_payload_parts
    assert audited.catalogue_object_files_verified == 3
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 2,
        "facet_assignments": 0,
        "computation_artifacts": 1,
    }

def test_v3_high_level_payload_apis_replay_identically_and_reject_conflicts_without_orphans() -> None:
    from sfra_memory.reader import MemoryReader
    from sfra_memory.store import IdempotencyConflict

    port = _candidate_port()
    store = MemoryStore(port)

    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-12T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    artifact_bytes = b"A" * 1_000_000
    artifact_first = store.append_artifact_payload_v3(
        artifact,
        artifact_bytes,
        event_id="store-v3-high-level-artifact-idempotency",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=artifact["created_at"],
    )
    artifact_replay = store.append_artifact_payload_v3(
        artifact,
        artifact_bytes,
        event_id="store-v3-high-level-artifact-idempotency",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=artifact["created_at"],
    )
    assert artifact_first.idempotent_replay is False
    assert artifact_replay.idempotent_replay is True
    assert artifact_replay.commit_sha == artifact_first.commit_sha
    assert artifact_replay.event_sha256 == artifact_first.event_sha256
    assert artifact_replay.object_sha256 == artifact_first.object_sha256
    assert port.commits == 1
    assert len(port.snapshots) == 2

    artifact_conflict_bytes = b"B" * 1_000_000
    with pytest.raises(IdempotencyConflict):
        store.append_artifact_payload_v3(
            artifact,
            artifact_conflict_bytes,
            event_id="store-v3-high-level-artifact-idempotency",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=artifact["created_at"],
        )
    assert port.head == artifact_first.commit_sha
    assert port.commits == 1
    assert len(port.snapshots) == 2

    interaction = sample_interaction(content="I" * 1_000_000)
    interaction_event_id = "store-v3-high-level-interaction-idempotency"
    interaction_first = store.append_interaction_record_v3(
        interaction,
        event_id=interaction_event_id,
        actor_type="user",
        actor_id="synthetic-test",
        created_at=interaction["created_at"],
    )
    interaction_replay = store.append_interaction_record_v3(
        interaction,
        event_id=interaction_event_id,
        actor_type="user",
        actor_id="synthetic-test",
        created_at=interaction["created_at"],
    )
    assert interaction_first.idempotent_replay is False
    assert interaction_replay.idempotent_replay is True
    assert interaction_replay.commit_sha == interaction_first.commit_sha
    assert interaction_replay.event_sha256 == interaction_first.event_sha256
    assert interaction_replay.object_sha256 == interaction_first.object_sha256
    assert interaction_first.sequence == 2
    assert port.commits == 2
    assert len(port.snapshots) == 3

    conflicting_interaction = sample_interaction(content="J" * 1_000_000)
    with pytest.raises(IdempotencyConflict):
        store.append_interaction_record_v3(
            conflicting_interaction,
            event_id=interaction_event_id,
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )
    assert port.head == interaction_first.commit_sha
    assert port.commits == 2
    assert len(port.snapshots) == 3

    final_snapshot = port.snapshots[interaction_first.commit_sha]
    artifact_record = json.loads(final_snapshot[artifact_first.object_path])
    interaction_record = json.loads(final_snapshot[interaction_first.object_path])
    artifact_parts = artifact_record["payload"]["parts"]
    interaction_parts = interaction_record["transcript_payload"]["parts"]

    reader = MemoryReader(port)
    assert reader.load_artifact_payload(
        artifact_first.object_sha256,
        commit_sha=interaction_first.commit_sha,
    ) == artifact_bytes
    assert reader.load_interaction_transcript(
        interaction_first.object_sha256,
        commit_sha=interaction_first.commit_sha,
    ) == interaction["entries"]

    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        interaction_first.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    expected_parts = len(artifact_parts) + len(interaction_parts)
    assert audited.complete is True
    assert audited.commit_sha == interaction_first.commit_sha
    assert audited.event_count == audited.verified_event_count == 2
    assert audited.event_record_file_count == 2
    assert audited.orphan_event_record_count == 0
    assert audited.payload_chunks_verified == expected_parts
    assert audited.payload_chunk_file_count == expected_parts
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.catalogue_object_files_verified == 2
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 1,
    }


@pytest.mark.parametrize(
    "total_bytes",
    [
        1,
        480 * 1024 - 1024,
        480 * 1024 - 1023,
        2 * (480 * 1024 - 1024) - 1,
        2 * (480 * 1024 - 1024),
        2 * (480 * 1024 - 1024) + 1,
        3 * (480 * 1024 - 1024) - 3,
        3 * (480 * 1024 - 1024) - 2,
        3 * (480 * 1024 - 1024),
        20 * 1024 * 1024,
    ],
)
def test_v3_high_level_chunk_partition_is_unique_minimal_and_blob_bounded(total_bytes: int) -> None:
    from sfra_memory.store import _candidate_v3_chunk_lengths

    target = 480 * 1024 - 1024
    lengths = _candidate_v3_chunk_lengths(total_bytes)
    part_count = len(lengths)

    assert all(1 <= length <= target for length in lengths)
    assert len(set(lengths)) == part_count
    assert sum(lengths) == total_bytes
    assert total_bytes <= part_count * target - part_count * (part_count - 1) // 2
    if part_count > 1:
        previous_parts = part_count - 1
        previous_capacity = (
            previous_parts * target - previous_parts * (previous_parts - 1) // 2
        )
        assert total_bytes > previous_capacity

def test_v3_high_level_payload_helpers_reject_total_size_over_limit_before_commit(monkeypatch) -> None:
    from sfra_memory import store as store_module

    port = _candidate_port()
    store = MemoryStore(port)
    before = port.head
    monkeypatch.setattr(store_module, "_MAX_ARTIFACT_BYTES", 64)

    oversized_interaction = sample_interaction(content="x" * 100)
    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript exceeds the configured total size limit",
    ):
        store.append_interaction_record_v3(
            oversized_interaction,
            event_id="store-v3-oversized-interaction-before-commit",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=oversized_interaction["created_at"],
        )

    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": "2026-12-12T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "synthetic-test", "version": "1", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    with pytest.raises(
        MemoryStoreError,
        match="artifact payload exceeds the configured total size limit",
    ):
        store.append_artifact_payload_v3(
            artifact,
            b"x" * 65,
            event_id="store-v3-oversized-artifact-before-commit",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=artifact["created_at"],
        )

    assert port.head == before
    assert port.commits == 0
    assert len(port.snapshots) == 1


def _seed_v3_assignment_environment(port) -> str:
    # The public Auditor always starts taxonomy replay from canonical sfra.core
    # v1 draft. Keep the synthetic artifact.kind fixture, but model it as that
    # initial draft and pin the updated exact taxonomy digest in the catalogue.
    seed_candidate_assignment_environment(port)
    snapshot = port.snapshots[port.head]
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(snapshot[taxonomy_path])
    taxonomy["status"] = "draft"
    taxonomy["review"] = None
    taxonomy["description"] = "Synthetic sfra.core v1 draft for candidate V3 assignment tests."
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)
    snapshot[taxonomy_path] = taxonomy_bytes
    catalogue = json.loads(snapshot["memory/v1/catalogue/current.json"])
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    catalogue["taxonomy"]["status"] = "draft"
    snapshot["memory/v1/catalogue/current.json"] = canonical_json_bytes(catalogue)
    return taxonomy_sha


def _v3_assignment_args(assignment, event_id, *, actor_type="assistant", actor_id="model"):
    return {
        "record": assignment,
        "record_kind": "facet_assignment",
        "event_id": event_id,
        "actor_type": actor_type,
        "actor_id": actor_id,
        "created_at": assignment["created_at"],
        "target_type": "facet_assignment",
    }


def _v3_assignment_with_taxonomy(taxonomy_sha, **kwargs):
    assignment = make_candidate_assignment(**kwargs)
    assignment["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    return assignment


def test_v3_store_appends_assignment_proposal_review_and_refreshes_lineage_anchor() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    proposal = _v3_assignment_with_taxonomy(taxonomy_sha)
    proposal_args = _v3_assignment_args(
        proposal,
        "store-v3-facet-proposal",
    )
    proposed = store.append_record_v3(**proposal_args)
    assert proposed.sequence == 1
    first_snapshot = port.snapshots[proposed.commit_sha]
    assert first_snapshot[proposed.object_path] == canonical_json_bytes(proposal)
    assert FACET_ASSIGNMENT_LINEAGE_HEAD_PATH in first_snapshot
    first_sidecar = json.loads(first_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    first_event_head = json.loads(first_snapshot[EVENT_LEDGER_HEAD_PATH])
    assert first_sidecar["event_count"] == 1
    assert first_sidecar["assignment_event_count"] == 1
    assert first_sidecar["event_ledger_root_sha256"] == first_event_head["root_sha256"]

    replay = store.append_record_v3(**proposal_args)
    assert replay.idempotent_replay is True
    assert replay.commit_sha == proposed.commit_sha
    assert replay.event_sha256 == proposed.event_sha256
    assert len(port.snapshots) == 2

    interaction = store.append_record_v3(
        **_append_args(
            "store-v3-interaction-between-assignment-events",
            sample_interaction("non-assignment event refreshes V3 lineage anchor"),
        )
    )
    middle_snapshot = port.snapshots[interaction.commit_sha]
    middle_sidecar = json.loads(middle_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    middle_event_head = json.loads(middle_snapshot[EVENT_LEDGER_HEAD_PATH])
    assert interaction.sequence == 2
    assert middle_sidecar["event_count"] == 2
    assert middle_sidecar["assignment_event_count"] == 1
    assert middle_sidecar["event_ledger_root_sha256"] == middle_event_head["root_sha256"]
    assert middle_sidecar["event_ledger_root_sha256"] != first_sidecar["event_ledger_root_sha256"]

    review_time = "2026-12-09T10:15:00Z"
    review = dict(proposal)
    review.update({
        "state": "rejected",
        "origin": "reviewer",
        "created_at": review_time,
        "supersedes": proposal["assignment_id"],
        "review": {
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "rejected",
        },
    })
    review["assignment_id"] = logical_record_id(review, "assignment_id")
    reviewed = store.append_record_v3(
        **_v3_assignment_args(review, "store-v3-facet-review", actor_type="user", actor_id="owner")
    )
    final_snapshot = port.snapshots[reviewed.commit_sha]
    final_event = json.loads(final_snapshot[event_record_path(reviewed.event_sha256)])
    final_sidecar = json.loads(final_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    final_event_head = json.loads(final_snapshot[EVENT_LEDGER_HEAD_PATH])
    assert reviewed.sequence == 3
    assert final_event["event_type"] == "facet_assignment_reviewed"
    assert final_sidecar["event_count"] == 3
    assert final_sidecar["assignment_event_count"] == 2
    assert final_sidecar["event_ledger_root_sha256"] == final_event_head["root_sha256"]

    lineage_root = final_snapshot[final_sidecar["lineage_root_path"]]
    lineage = FacetAssignmentLineageIndex.from_root_descriptor(port, reviewed.commit_sha, lineage_root)
    successor = lineage.get_reviewed_successor_reference(proposal["assignment_id"])
    assert successor is not None
    assert successor.assignment_sha256 == reviewed.object_sha256
    assert successor.sequence == 3

    page = MemoryReader(port).read_catalogue_page(
        "facet_assignments",
        limit=10,
        commit_sha=reviewed.commit_sha,
    )
    assert len(page["items"]) == 2
    assert set(page["items"]) == {proposed.object_sha256, reviewed.object_sha256}

    audited = audit_event_ledger_stream(
        port,
        reviewed.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 3
    assert audited.facet_assignment_events_verified == 2
    assert audited.facet_assignment_reviews_verified == 1
    assert audited.facet_assignment_reference_file_count == 2
    assert audited.orphan_facet_assignment_reference_count == 0
    assert audited.catalogue_object_files_verified == 3
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 2,
        "computation_artifacts": 0,
    }


def test_v3_store_bootstraps_empty_lineage_sidecar_once_for_legacy_ordinary_history() -> None:
    port = _candidate_port()
    store = MemoryStore(port)
    history_scans: list[int] = []
    original_scan = store._candidate_event_history_has_facet_assignments

    def track_history_scan(head, event_pair):
        history_scans.append(event_pair.event_count)
        return original_scan(head, event_pair)

    store._candidate_event_history_has_facet_assignments = track_history_scan

    # Model a legacy V3 commit created before the companion lineage sidecar
    # was introduced. The first append below must scan that old prefix once.
    legacy = store.append_record_v3(
        **_append_args(
            "store-v3-legacy-no-lineage-sidecar",
            sample_interaction("legacy ordinary V3 event predating lineage sidecar"),
        )
    )
    legacy_sidecar = port.read_file(
        legacy.commit_sha,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    )
    assert legacy_sidecar is not None
    legacy_head_without_sidecar = port.commit_files(
        {},
        expected_head=legacy.commit_sha,
        message="synthetic legacy V3 descendant without lineage sidecar",
        remove_paths=(FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,),
    )
    assert legacy_head_without_sidecar != legacy.commit_sha
    assert port.read_file(
        legacy.commit_sha,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    ) == legacy_sidecar
    assert port.read_file(
        legacy_head_without_sidecar,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    ) is None
    history_scans.clear()

    # The next normal V3 append checks the one-record historical prefix, then
    # atomically creates an empty lineage sidecar at its new EventLedger root.
    first = store.append_record_v3(
        **_append_args(
            "store-v3-empty-lineage-bootstrap-first",
            sample_interaction("first append upgrades legacy lineage state"),
        )
    )
    first_snapshot = port.snapshots[first.commit_sha]
    first_sidecar = json.loads(first_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    first_event_head = json.loads(first_snapshot[EVENT_LEDGER_HEAD_PATH])
    assert first.sequence == 2
    assert first_sidecar["event_count"] == 2
    assert first_sidecar["assignment_event_count"] == 0
    assert first_sidecar["event_ledger_root_sha256"] == first_event_head["root_sha256"]
    empty_lineage_root_sha = first_sidecar["lineage_root_sha256"]
    assert history_scans == [1]

    # Once present, every subsequent append refreshes the sidecar anchor
    # without scanning the EventRecord prefix again.
    second = store.append_record_v3(
        **_append_args(
            "store-v3-empty-lineage-bootstrap-second",
            sample_interaction("second append reuses the bootstrapped empty lineage"),
        )
    )
    second_snapshot = port.snapshots[second.commit_sha]
    second_sidecar = json.loads(second_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    second_event_head = json.loads(second_snapshot[EVENT_LEDGER_HEAD_PATH])
    assert second.sequence == 3
    assert second_sidecar["event_count"] == 3
    assert second_sidecar["assignment_event_count"] == 0
    assert second_sidecar["lineage_root_sha256"] == empty_lineage_root_sha
    assert second_sidecar["event_ledger_root_sha256"] == second_event_head["root_sha256"]
    assert second_sidecar["event_ledger_root_sha256"] != first_sidecar["event_ledger_root_sha256"]
    assert history_scans == [1]
    assert port.commits == 4
    assert len(port.snapshots) == 5
    assert port.force_used is False

    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        second.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.commit_sha == second.commit_sha
    assert audited.event_count == audited.verified_event_count == 3
    assert audited.facet_assignment_events_verified == 0
    assert audited.facet_assignment_reference_file_count == 0
    assert audited.orphan_facet_assignment_reference_count == 0
    assert audited.orphan_event_record_count == 0
    assert audited.catalogue_object_files_verified == 3
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 3,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v3_store_refuses_missing_lineage_sidecar_after_assignment_history() -> None:
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    proposal = _v3_assignment_with_taxonomy(taxonomy_sha)
    proposed = MemoryStore(port).append_record_v3(
        **_v3_assignment_args(proposal, "store-v3-missing-lineage-sidecar-seed")
    )
    original_sidecar = port.read_file(
        proposed.commit_sha,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    )
    assert original_sidecar is not None

    # Model a damaged descendant snapshot through an immutable commit. Never
    # delete bytes behind the already-issued proposal SHA.
    sidecarless_commit = port.commit_files(
        {},
        expected_head=proposed.commit_sha,
        message="synthetic descendant with missing assignment lineage sidecar",
        remove_paths=(FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,),
    )
    assert sidecarless_commit != proposed.commit_sha
    assert port.read_file(
        proposed.commit_sha,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    ) == original_sidecar
    assert port.read_file(
        sidecarless_commit,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    ) is None

    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(MemoryStoreError, match="required lineage sidecar"):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "store-v3-refuses-missing-sidecar-next-append",
                sample_interaction("do not silently ignore assignment history"),
            )
        )
    assert port.head == sidecarless_commit
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


def test_v3_store_rejects_cardinality_conflict_and_second_review_successor() -> None:
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal = _v3_assignment_with_taxonomy(taxonomy_sha)
    first = store.append_record_v3(
        **_v3_assignment_args(proposal, "store-v3-cardinality-first")
    )

    conflicting = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.two",
        created_at="2026-12-09T10:05:00Z",
    )
    with pytest.raises(MemorySchemaError, match="candidate facet assignment failed"):
        store.append_record_v3(
            **_v3_assignment_args(conflicting, "store-v3-cardinality-conflict")
        )
    assert port.head == first.commit_sha
    assert len(port.snapshots) == 2

    review_time = "2026-12-09T10:15:00Z"
    def review_child(state, timestamp, event_id):
        child = dict(proposal)
        child.update({
            "state": state,
            "origin": "reviewer",
            "created_at": timestamp,
            "supersedes": proposal["assignment_id"],
            "review": {
                "reviewer": "owner",
                "reviewed_at": timestamp,
                "outcome": state,
            },
        })
        child["assignment_id"] = logical_record_id(child, "assignment_id")
        return store.append_record_v3(
            **_v3_assignment_args(child, event_id, actor_type="user", actor_id="owner")
        )

    rejected = review_child("rejected", review_time, "store-v3-first-review-successor")
    assert rejected.sequence == 2
    with pytest.raises(MemorySchemaError, match="candidate facet assignment failed"):
        review_child("rejected", "2026-12-09T10:16:00Z", "store-v3-second-review-successor")
    assert port.head == rejected.commit_sha
    assert len(port.snapshots) == 3

def test_v3_assignment_retry_reloads_lineage_after_competing_interaction_append() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal = _v3_assignment_with_taxonomy(taxonomy_sha)
    proposed = store.append_record_v3(
        **_v3_assignment_args(proposal, "store-v3-lineage-race-proposal")
    )

    review_time = "2026-12-09T10:15:00Z"
    review = dict(proposal)
    review.update({
        "state": "rejected",
        "origin": "reviewer",
        "created_at": review_time,
        "supersedes": proposal["assignment_id"],
        "review": {
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "rejected",
        },
    })
    review["assignment_id"] = logical_record_id(review, "assignment_id")

    original_commit_files = port.commit_files
    race = {"pending": True, "competing_result": None, "commit_attempts": 0}

    def competing_commit_files(updates, *, expected_head, message, branch=BRANCH):
        race["commit_attempts"] += 1
        if race["pending"]:
            race["pending"] = False
            # A real candidate V3 Interaction append wins while the assignment
            # review is trying to commit against the proposal-only exact HEAD.
            race["competing_result"] = MemoryStore(port).append_record_v3(
                **_append_args(
                    "store-v3-lineage-race-interaction",
                    sample_interaction("competing interaction refreshes the lineage anchor"),
                    created_at="2026-12-09T10:10:00Z",
                )
            )
        return original_commit_files(
            updates,
            expected_head=expected_head,
            message=message,
            branch=branch,
        )

    port.commit_files = competing_commit_files
    reviewed = MemoryStore(port).append_record_v3(
        **_v3_assignment_args(
            review,
            "store-v3-lineage-race-review",
            actor_type="user",
            actor_id="owner",
        )
    )

    assert race["competing_result"] is not None
    assert race["competing_result"].sequence == 2
    assert race["competing_result"].commit_sha != proposed.commit_sha
    assert reviewed.sequence == 3
    assert reviewed.commit_sha == port.head
    assert reviewed.commit_sha != race["competing_result"].commit_sha
    assert race["commit_attempts"] == 3  # stale review, nested competitor append, successful retry
    assert port.commits == 3
    assert port.force_used is False

    final_snapshot = port.snapshots[reviewed.commit_sha]
    event_head = json.loads(final_snapshot[EVENT_LEDGER_HEAD_PATH])
    lineage_head = json.loads(final_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    review_event = json.loads(final_snapshot[event_record_path(reviewed.event_sha256)])
    assert event_head["event_count"] == 3
    assert event_head["sequence"] == 3
    assert review_event["previous_event_sha256"] == race["competing_result"].event_sha256
    assert lineage_head["event_count"] == 3
    assert lineage_head["assignment_event_count"] == 2
    assert lineage_head["event_ledger_root_sha256"] == event_head["root_sha256"]

    lineage_root = final_snapshot[lineage_head["lineage_root_path"]]
    lineage = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        reviewed.commit_sha,
        lineage_root,
    )
    successor = lineage.get_reviewed_successor_reference(proposal["assignment_id"])
    assert successor is not None
    assert successor.assignment_sha256 == reviewed.object_sha256
    assert successor.sequence == 3

    audited = audit_event_ledger_stream(
        port,
        reviewed.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 3
    assert audited.facet_assignment_events_verified == 2
    assert audited.facet_assignment_reviews_verified == 1
    assert audited.facet_assignment_reference_file_count == 2
    assert audited.orphan_facet_assignment_reference_count == 0
    assert audited.catalogue_object_files_verified == 3
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 2,
        "computation_artifacts": 0,
    }

def test_v3_store_assignment_is_visible_to_public_reader_facet_query_at_exact_commit() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    source_commit = "a" * 40
    artifact_created_at = "2026-12-12T12:05:00Z"
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": artifact_created_at,
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": source_commit,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    artifact_payload = b"synthetic V3 artifact for facet query" + (b"x" * 32_000)
    appended_artifact = store.append_artifact_payload_v3(
        artifact,
        artifact_payload,
        event_id="store-v3-reader-facet-query-artifact",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=artifact_created_at,
    )
    persisted_artifact = json.loads(
        port.snapshots[appended_artifact.commit_sha][appended_artifact.object_path]
    )

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-12T12:06:00Z",
    )
    assignment["target"].update({
        "target_id": appended_artifact.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": source_commit,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    appended_assignment = store.append_record_v3(
        **_v3_assignment_args(
            assignment,
            "store-v3-reader-facet-query-assignment",
        )
    )

    reader = MemoryReader(port)
    result = reader.query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_assignment.commit_sha,
    )
    assert result["memory_commit_sha"] == appended_assignment.commit_sha
    assert result["family_match_counts"] == {"artifacts": 1}
    assert result["total_matches"] == 1
    assert result["candidate_window_full"] is False
    assert len(result["results"]) == 1
    selected = result["results"][0]
    assert selected["family"] == "artifacts"
    assert selected["object_sha256"] == appended_artifact.object_sha256
    assert selected["record"]["artifact_id"] == appended_artifact.logical_id
    assert selected["facet_assignments"] == [assignment]
    assert reader.load_artifact_payload(
        appended_artifact.object_sha256,
        commit_sha=appended_assignment.commit_sha,
    ) == artifact_payload


    review_time = "2026-12-12T12:07:00Z"
    reviewed_assignment = dict(assignment)
    reviewed_assignment.update({
        "state": "rejected",
        "origin": "reviewer",
        "created_at": review_time,
        "supersedes": assignment["assignment_id"],
        "review": {
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "rejected",
        },
    })
    reviewed_assignment["assignment_id"] = logical_record_id(
        reviewed_assignment,
        "assignment_id",
    )
    appended_review = store.append_record_v3(
        **_v3_assignment_args(
            reviewed_assignment,
            "store-v3-reader-facet-query-review",
            actor_type="user",
            actor_id="owner",
        )
    )

    reviewed_result = MemoryReader(port).query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("rejected",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_review.commit_sha,
    )
    assert reviewed_result["memory_commit_sha"] == appended_review.commit_sha
    assert reviewed_result["family_match_counts"] == {"artifacts": 1}
    assert reviewed_result["total_matches"] == 1
    assert len(reviewed_result["results"]) == 1
    reviewed_selected = reviewed_result["results"][0]
    assert reviewed_selected["object_sha256"] == appended_artifact.object_sha256
    assert reviewed_selected["facet_assignments"] == [
        assignment,
        reviewed_assignment,
    ]
    assert MemoryReader(port).load_artifact_payload(
        appended_artifact.object_sha256,
        commit_sha=appended_review.commit_sha,
    ) == artifact_payload

    confirmed_result = MemoryReader(port).query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("confirmed",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_review.commit_sha,
    )
    assert confirmed_result["memory_commit_sha"] == appended_review.commit_sha
    assert confirmed_result["results"] == []

    audited = audit_event_ledger_stream(
        port,
        appended_review.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.commit_sha == appended_review.commit_sha
    assert audited.event_count == audited.verified_event_count == 3
    assert audited.event_record_file_count == 3
    assert audited.payload_chunk_file_count == 1
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.facet_assignment_events_verified == 2
    assert audited.facet_assignment_reference_file_count == 2
    assert audited.orphan_facet_assignment_reference_count == 0
    assert audited.facet_assignment_reviews_verified == 1
    assert audited.catalogue_object_files_verified == 3
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 0,
        "facet_assignments": 2,
        "computation_artifacts": 1,
    }


def test_v3_store_rejects_deeply_nested_chunked_interaction_before_commit() -> None:
    record = sample_interaction(content="")
    depth = 10_000
    transcript_bytes = (
        b'[{"entry_type":"message","nested":'
        + (b'{"x":' * depth)
        + b"0"
        + (b"}" * depth)
        + b"}]"
    )
    split_at = len(transcript_bytes) // 2
    chunks = (transcript_bytes[:split_at], transcript_bytes[split_at:])
    parts = []
    additional = {}
    for chunk in chunks:
        digest = content_digest(chunk)
        part_path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
        parts.append(
            PayloadChunkManifestPart(
                path=part_path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=SHA256_PREFIX_2_V1,
            )
        )
        additional[part_path] = chunk

    record["entries"] = []
    record["transcript_payload"] = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type="application/vnd.sfra.interaction-entries+json",
        sha256=content_digest(transcript_bytes),
        byte_size=len(transcript_bytes),
        parts=parts,
        expected_media_type="application/vnd.sfra.interaction-entries+json",
    )

    port = _candidate_port()
    original_head = port.head
    with pytest.raises(
        MemoryStoreError,
        match="chunked interaction transcript is not canonical JSON entries",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "store-v3-deeply-nested-interaction",
                record,
                additional,
            )
        )

    # A deeply nested but well-formed JSON object must fail closed through the
    # Store contract, without leaking RecursionError or publishing partial blobs.
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_store_appends_knowledge_entities_and_relations_with_exact_registry_validation() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)

    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-knowledge-a",
        "Synthetic V3 Person A",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-knowledge-b",
        "Synthetic V3 Person B",
    )

    def append_knowledge(record, event_id, target_type):
        return store.append_record_v3(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-v3-test",
            created_at=record["created_at"],
            target_type=target_type,
        )

    first = append_knowledge(entity_a, "store-v3-knowledge-entity-a", "entity")
    assert first.sequence == 1
    replay = append_knowledge(entity_a, "store-v3-knowledge-entity-a", "entity")
    assert replay.idempotent_replay is True
    assert replay.commit_sha == first.commit_sha
    assert replay.object_sha256 == first.object_sha256
    assert len(port.snapshots) == 2

    second = append_knowledge(entity_b, "store-v3-knowledge-entity-b", "entity")
    entity_a_revision = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-knowledge-a",
        "Synthetic V3 Person A revised",
        supersedes=entity_a["record_id"],
    )
    entity_a_revision["created_at"] = "2026-12-09T12:01:00Z"
    entity_a_revision["record_id"] = logical_record_id(
        entity_a_revision,
        "record_id",
    )
    revised = append_knowledge(
        entity_a_revision,
        "store-v3-knowledge-entity-a-revision",
        "entity",
    )
    assert revised.sequence == 3
    assert entity_a_revision["body"]["entity"]["entity_id"] == entity_a["body"]["entity"]["entity_id"]
    assert entity_a_revision["record_id"] != entity_a["record_id"]
    assert entity_a_revision["supersedes"] == entity_a["record_id"]

    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "synthetic-v3-fixture"},
    )
    relation["created_at"] = "2026-12-09T12:02:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")
    fourth = append_knowledge(relation, "store-v3-knowledge-relation", "relation")
    assert (first.sequence, second.sequence, revised.sequence, fourth.sequence) == (1, 2, 3, 4)

    snapshot = port.snapshots[fourth.commit_sha]
    event = json.loads(snapshot[event_record_path(fourth.event_sha256)])
    assert event["metadata"] == {"record_kind": "knowledge_record"}
    assert event["target"] == {
        "target_type": "relation",
        "target_id": relation["record_id"],
    }

    catalogue = json.loads(snapshot["memory/v1/catalogue/current.json"])
    knowledge_pointer = catalogue["catalogue_indexes"]["knowledge_records"]
    assert knowledge_pointer["count"] == 4
    page = MemoryReader(port).read_catalogue_page(
        "knowledge_records",
        limit=10,
        commit_sha=fourth.commit_sha,
    )
    assert page["items"] == [
        first.object_sha256,
        second.object_sha256,
        revised.object_sha256,
        fourth.object_sha256,
    ]
    assert page["next_cursor"] is None

    audited = audit_event_ledger_stream(
        port,
        fourth.commit_sha,
        page_size=2,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 4
    assert audited.catalogue_object_files_verified == 4
    assert audited.orphan_event_record_count == 0
    assert audited.orphan_facet_assignment_reference_count == 0
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 4,
        "interaction_records": 0,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }

    before_head = port.head
    before_commits = port.commits
    invalid_relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        "ent:" + "f" * 64,
        {"scope": "synthetic-missing-endpoint"},
    )
    with pytest.raises(MemorySchemaError, match="candidate entity identity or relation link"):
        append_knowledge(
            invalid_relation,
            "store-v3-knowledge-relation-missing-endpoint",
            "relation",
        )
    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == 5


def test_v3_knowledge_idempotent_replay_rejects_corrupt_current_entity_registry() -> None:
    port = _candidate_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)

    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-idempotent-registry-a",
        "Synthetic idempotency endpoint A",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-idempotent-registry-b",
        "Synthetic idempotency endpoint B",
    )

    def append_knowledge(record, event_id, target_type):
        return store.append_record_v3(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-idempotency-registry-test",
            created_at=record["created_at"],
            target_type=target_type,
        )

    first = append_knowledge(entity_a, "v3-idempotent-registry-entity-a", "entity")
    second = append_knowledge(entity_b, "v3-idempotent-registry-entity-b", "entity")
    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "synthetic-idempotent-registry"},
    )
    relation["created_at"] = "2026-12-12T19:10:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")
    event_id = "v3-idempotent-registry-relation"
    appended = append_knowledge(relation, event_id, "relation")

    original_endpoint = port.read_file(appended.commit_sha, second.object_path)
    assert original_endpoint == canonical_json_bytes(entity_b)
    corrupted_endpoint = canonical_json_bytes({
        "format": "sfra.knowledge-record.v1",
        "record_kind": "entity",
        "record_id": second.logical_id,
        "body": {"entity": {"entity_id": entity_b["body"]["entity"]["entity_id"]}},
    })
    corrupted_commit = port.commit_files(
        {second.object_path: corrupted_endpoint},
        expected_head=appended.commit_sha,
        message="synthetic descendant with corrupt Entity endpoint object",
        branch=BRANCH,
    )
    assert corrupted_commit != appended.commit_sha
    assert port.read_file(appended.commit_sha, second.object_path) == original_endpoint
    assert port.read_file(corrupted_commit, second.object_path) == corrupted_endpoint

    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(
        MemorySchemaError,
        match="candidate knowledge catalogue references a missing or corrupt object",
    ):
        append_knowledge(relation, event_id, "relation")

    assert port.head == corrupted_commit
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots
    assert first.sequence == 1
    assert second.sequence == 2
    assert appended.sequence == 3


def test_v3_entity_idempotent_replay_rejects_corrupt_unrelated_registry_member() -> None:
    port = _candidate_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)

    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-idempotent-registry-entity-a",
        "Synthetic replayed Entity",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-idempotent-registry-entity-b",
        "Synthetic unrelated Registry member",
    )

    def append_entity(record, event_id):
        return store.append_record_v3(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-idempotent-entity-registry-test",
            created_at=record["created_at"],
            target_type="entity",
        )

    event_id = "v3-idempotent-registry-entity-replay"
    replayed_entity = append_entity(entity_a, event_id)
    unrelated_entity = append_entity(
        entity_b,
        "v3-idempotent-registry-unrelated-entity",
    )

    original_replayed_bytes = port.read_file(
        unrelated_entity.commit_sha,
        replayed_entity.object_path,
    )
    original_unrelated_bytes = port.read_file(
        unrelated_entity.commit_sha,
        unrelated_entity.object_path,
    )
    assert original_replayed_bytes == canonical_json_bytes(entity_a)
    assert original_unrelated_bytes == canonical_json_bytes(entity_b)

    # Corrupt a different Registry member in a new immutable descendant.
    # The replayed Entity's own EventRecord/object remain valid, so only the
    # current whole-registry validation can reject this idempotent replay.
    corrupted_unrelated_bytes = canonical_json_bytes({
        "format": "sfra.knowledge-record.v1",
        "record_kind": "entity",
        "record_id": unrelated_entity.logical_id,
        "body": {"entity": {
            "entity_id": entity_b["body"]["entity"]["entity_id"],
        }},
    })
    corrupted_commit = port.commit_files(
        {unrelated_entity.object_path: corrupted_unrelated_bytes},
        expected_head=unrelated_entity.commit_sha,
        message="synthetic descendant with corrupt unrelated Entity Registry member",
        branch=BRANCH,
    )
    assert corrupted_commit != unrelated_entity.commit_sha
    assert port.read_file(corrupted_commit, replayed_entity.object_path) == original_replayed_bytes
    assert port.read_file(corrupted_commit, unrelated_entity.object_path) == corrupted_unrelated_bytes
    assert port.read_file(unrelated_entity.commit_sha, unrelated_entity.object_path) == original_unrelated_bytes

    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(
        MemorySchemaError,
        match="candidate knowledge catalogue references a missing or corrupt object",
    ):
        append_entity(entity_a, event_id)

    assert port.head == corrupted_commit
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots
    assert replayed_entity.sequence == 1
    assert unrelated_entity.sequence == 2


def test_v3_entity_revision_fast_forward_race_rejects_stale_competing_successor() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    _install_candidate_knowledge_schema(port)

    base_entity = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-knowledge-race",
        "Synthetic race base",
    )
    base = MemoryStore(port).append_record_v3(
        base_entity,
        record_kind="knowledge_record",
        event_id="store-v3-knowledge-race-base",
        actor_type="system",
        actor_id="synthetic-v3-test",
        created_at=base_entity["created_at"],
        target_type="entity",
    )

    winner = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-knowledge-race",
        "Synthetic winning revision",
        supersedes=base.logical_id,
    )
    winner["created_at"] = "2026-12-09T12:01:00Z"
    winner["record_id"] = logical_record_id(winner, "record_id")

    loser = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-knowledge-race",
        "Synthetic stale competing revision",
        supersedes=base.logical_id,
    )
    loser["created_at"] = "2026-12-09T12:02:00Z"
    loser["record_id"] = logical_record_id(loser, "record_id")
    loser_object_sha = content_digest(canonical_json_bytes(loser))

    original_commit_files = port.commit_files
    race = {"pending": True, "winner_result": None, "commit_attempts": 0}

    def competing_commit_files(updates, *, expected_head, message, branch=BRANCH):
        race["commit_attempts"] += 1
        if race["pending"]:
            race["pending"] = False
            # The competing writer advances the exact head after the outer
            # writer has validated its predecessor but before its commit.
            race["winner_result"] = MemoryStore(port).append_record_v3(
                winner,
                record_kind="knowledge_record",
                event_id="store-v3-knowledge-race-winner",
                actor_type="system",
                actor_id="synthetic-v3-test",
                created_at=winner["created_at"],
                target_type="entity",
            )
        return original_commit_files(
            updates,
            expected_head=expected_head,
            message=message,
            branch=branch,
        )

    port.commit_files = competing_commit_files
    with pytest.raises(
        MemorySchemaError,
        match="candidate entity identity or relation link failed validation",
    ):
        MemoryStore(port).append_record_v3(
            loser,
            record_kind="knowledge_record",
            event_id="store-v3-knowledge-race-loser",
            actor_type="system",
            actor_id="synthetic-v3-test",
            created_at=loser["created_at"],
            target_type="entity",
        )

    winner_result = race["winner_result"]
    assert winner_result is not None
    assert winner_result.sequence == 2
    assert race["commit_attempts"] == 2  # stale outer attempt plus nested winner
    assert port.head == winner_result.commit_sha
    assert port.commits == 2
    assert len(port.snapshots) == 3

    snapshot = port.snapshots[port.head]
    event_head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    assert event_head["event_count"] == 2
    catalogue = json.loads(snapshot["memory/v1/catalogue/current.json"])
    assert catalogue["catalogue_indexes"]["knowledge_records"]["count"] == 2

    page = MemoryReader(port).read_catalogue_page(
        "knowledge_records",
        limit=10,
        commit_sha=port.head,
    )
    assert page["items"] == [base.object_sha256, winner_result.object_sha256]
    winner_payload = MemoryReader(port)._load_v2_catalogue_object(
        port.head,
        winner_result.object_sha256,
        label="winning synthetic knowledge revision",
    )
    assert winner_payload["body"]["entity"]["preferred_label"] == "Synthetic winning revision"
    assert loser_object_sha not in page["items"]

    audited = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 2
    assert audited.orphan_event_record_count == 0
    assert audited.orphan_facet_assignment_reference_count == 0
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 2,
        "interaction_records": 0,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v3_store_rejects_entity_facet_assignment_target_missing_from_exact_registry() -> None:
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    _install_candidate_knowledge_schema(port)
    snapshot = port.snapshots[port.head]

    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(snapshot[taxonomy_path])
    facet = next(item for item in taxonomy["facets"] if item.get("facet_id") == "artifact.kind")
    facet["applies_to"] = sorted(set(facet["applies_to"]) | {"entity"})
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)
    snapshot[taxonomy_path] = taxonomy_bytes
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(snapshot[catalogue_path])
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    snapshot[catalogue_path] = canonical_json_bytes(catalogue)

    assignment_schema_path = "memory/v1/schemas/facet-assignment.schema.json"
    assignment_schema = json.loads(snapshot[assignment_schema_path])
    assignment_schema["properties"]["target"]["properties"]["target_type"] = {
        "enum": ["artifact", "entity"]
    }
    snapshot[assignment_schema_path] = canonical_json_bytes(assignment_schema)

    store = MemoryStore(port)
    entity = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/new-assignment-entity-target",
        "Synthetic existing Registry entity",
    )
    appended_entity = store.append_record_v3(
        entity,
        record_kind="knowledge_record",
        event_id="store-v3-new-assignment-entity-existing-record",
        actor_type="system",
        actor_id="synthetic-v3-test",
        created_at=entity["created_at"],
        target_type="entity",
    )

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-09T12:04:00Z",
    )
    assignment["target"].update({
        "target_type": "entity",
        "target_id": "ent:" + "f" * 64,
        "content_hash": content_digest(canonical_json_bytes(entity)),
        "source_commit_sha": "a" * 40,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)

    with pytest.raises(
        MemorySchemaError,
        match="candidate facet assignment entity target is missing from the exact knowledge registry",
    ):
        store.append_record_v3(
            **_v3_assignment_args(
                assignment,
                "store-v3-new-assignment-entity-target-missing",
            )
        )

    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots
    assert appended_entity.sequence == 1


def test_v3_public_auditor_rejects_orphan_entity_facet_target(monkeypatch) -> None:
    from sfra_memory.event_ledger import (
        EventLedgerStreamAuditError,
        audit_event_ledger_stream,
    )

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    _install_candidate_knowledge_schema(port)
    snapshot = port.snapshots[port.head]

    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(snapshot[taxonomy_path])
    facet = next(item for item in taxonomy["facets"] if item.get("facet_id") == "artifact.kind")
    facet["applies_to"] = sorted(set(facet["applies_to"]) | {"entity"})
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)
    snapshot[taxonomy_path] = taxonomy_bytes
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(snapshot[catalogue_path])
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    snapshot[catalogue_path] = canonical_json_bytes(catalogue)

    assignment_schema_path = "memory/v1/schemas/facet-assignment.schema.json"
    assignment_schema = json.loads(snapshot[assignment_schema_path])
    assignment_schema["properties"]["target"]["properties"]["target_type"] = {
        "enum": ["artifact", "entity"]
    }
    snapshot[assignment_schema_path] = canonical_json_bytes(assignment_schema)

    store = MemoryStore(port)
    entity = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/auditor-orphan-entity-target",
        "Synthetic auditor entity target",
    )
    appended_entity = store.append_record_v3(
        entity,
        record_kind="knowledge_record",
        event_id="store-v3-auditor-orphan-entity-entity",
        actor_type="system",
        actor_id="synthetic-v3-test",
        created_at=entity["created_at"],
        target_type="entity",
    )

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-09T12:04:00Z",
    )
    assignment["target"].update({
        "target_type": "entity",
        "target_id": "ent:" + "f" * 64,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")

    # Simulate a legacy/corrupted immutable snapshot written before the Store
    # target-membership guard existed. The public Auditor must still reject it.
    monkeypatch.setattr(
        store,
        "_validate_candidate_entity_registry_append",
        lambda *_args, **_kwargs: None,
    )
    orphan_result = store.append_record_v3(
        **_v3_assignment_args(
            assignment,
            "store-v3-auditor-orphan-entity-facet-assignment",
        )
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="facet assignment entity target is missing from prior Entity Registry events",
    ):
        audit_event_ledger_stream(
            port,
            orphan_result.commit_sha,
            page_size=1,
        )

    assert orphan_result.sequence == appended_entity.sequence + 1
    assert port.head == orphan_result.commit_sha


def test_v3_reader_attaches_relation_facet_assignment_and_rejects_missing_relation_target(monkeypatch) -> None:
    from sfra_memory.event_ledger import (
        EventLedgerStreamAuditError,
        audit_event_ledger_stream,
    )
    from sfra_memory.reader import MemoryReadError, MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    _install_candidate_knowledge_schema(port)
    snapshot = port.snapshots[port.head]

    # Reuse the synthetic artifact.kind facet for a relation-target regression.
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(snapshot[taxonomy_path])
    facet = next(item for item in taxonomy["facets"] if item.get("facet_id") == "artifact.kind")
    facet["applies_to"] = sorted(set(facet["applies_to"]) | {"relation"})
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)
    snapshot[taxonomy_path] = taxonomy_bytes
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(snapshot[catalogue_path])
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    snapshot[catalogue_path] = canonical_json_bytes(catalogue)

    # The default test schema is artifact-only. Permit relation while retaining
    # every other target-field requirement from the same exact synthetic schema.
    assignment_schema_path = "memory/v1/schemas/facet-assignment.schema.json"
    assignment_schema = json.loads(snapshot[assignment_schema_path])
    assignment_schema["properties"]["target"]["properties"]["target_type"] = {
        "enum": ["artifact", "relation"]
    }
    snapshot[assignment_schema_path] = canonical_json_bytes(assignment_schema)

    store = MemoryStore(port)
    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/relation-facet-a",
        "Synthetic relation facet A",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/relation-facet-b",
        "Synthetic relation facet B",
    )
    first = store.append_record_v3(
        entity_a,
        record_kind="knowledge_record",
        event_id="store-v3-relation-facet-entity-a",
        actor_type="system",
        actor_id="synthetic-v3-test",
        created_at=entity_a["created_at"],
        target_type="entity",
    )
    second = store.append_record_v3(
        entity_b,
        record_kind="knowledge_record",
        event_id="store-v3-relation-facet-entity-b",
        actor_type="system",
        actor_id="synthetic-v3-test",
        created_at=entity_b["created_at"],
        target_type="entity",
    )
    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "synthetic-relation-facet"},
    )
    relation["created_at"] = "2026-12-09T12:01:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")
    appended_relation = store.append_record_v3(
        relation,
        record_kind="knowledge_record",
        event_id="store-v3-relation-facet-relation",
        actor_type="system",
        actor_id="synthetic-v3-test",
        created_at=relation["created_at"],
        target_type="relation",
    )

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-09T12:02:00Z",
    )
    assignment["target"].update({
        "target_type": "relation",
        "target_id": relation["body"]["relation"]["relation_id"],
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    appended_assignment = store.append_record_v3(
        **_v3_assignment_args(
            assignment,
            "store-v3-relation-facet-assignment",
        )
    )

    reader = MemoryReader(port)
    selected = reader.query_knowledge_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        limit=10,
        commit_sha=appended_assignment.commit_sha,
    )
    assert selected["memory_commit_sha"] == appended_assignment.commit_sha
    assert selected["total_matches"] == 1
    assert selected["results"][0]["record"]["record_id"] == appended_relation.logical_id
    assert selected["results"][0]["facet_assignments"] == [assignment]

    missing_relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        "ent:" + "f" * 64,
        {"scope": "synthetic-missing-relation"},
    )
    orphan = dict(assignment)
    orphan["target"] = dict(assignment["target"])
    orphan["target"]["target_id"] = missing_relation["body"]["relation"]["relation_id"]
    orphan["created_at"] = "2026-12-09T12:03:00Z"
    orphan["assignment_id"] = logical_record_id(orphan, "assignment_id")
    before_orphan_head = port.head
    before_orphan_commits = port.commits
    before_orphan_snapshots = len(port.snapshots)

    with pytest.raises(
        MemorySchemaError,
        match="candidate facet assignment relation target is missing",
    ):
        store.append_record_v3(
            **_v3_assignment_args(
                orphan,
                "store-v3-orphan-relation-facet-assignment",
            )
        )

    assert port.head == before_orphan_head
    assert port.commits == before_orphan_commits
    assert len(port.snapshots) == before_orphan_snapshots

    # Preserve the Reader's independent fail-closed regression for a corrupted
    # or legacy snapshot produced outside the current Store validation path.
    monkeypatch.setattr(
        store,
        "_validate_candidate_entity_registry_append",
        lambda *_args, **_kwargs: None,
    )
    orphan_result = store.append_record_v3(
        **_v3_assignment_args(
            orphan,
            "store-v3-orphan-relation-facet-assignment",
        )
    )

    with pytest.raises(
        MemoryReadError,
        match="knowledge facet assignment points to a missing knowledge record",
    ):
        MemoryReader(port).query_knowledge_records(
            [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
            states=("proposed",),
            limit=10,
            commit_sha=orphan_result.commit_sha,
        )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="facet assignment relation target is missing from prior Entity Registry events",
    ):
        audit_event_ledger_stream(
            port,
            orphan_result.commit_sha,
            page_size=2,
        )

    assert orphan_result.sequence == appended_assignment.sequence + 1
    assert port.head == orphan_result.commit_sha
    assert first.sequence == 1
    assert second.sequence == 2
    assert appended_relation.sequence == 3


def test_v3_store_rejects_unsupported_superseded_assignment_before_commit() -> None:
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    proposal = _v3_assignment_with_taxonomy(taxonomy_sha)
    proposed = store.append_record_v3(
        **_v3_assignment_args(proposal, "store-v3-superseded-proposal")
    )
    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)

    proposed_with_predecessor = dict(proposal)
    proposed_with_predecessor.update({
        "state": "proposed",
        "origin": "model",
        "created_at": "2026-12-09T10:16:00Z",
        "supersedes": proposal["assignment_id"],
        "review": None,
    })
    proposed_with_predecessor["assignment_id"] = logical_record_id(
        proposed_with_predecessor,
        "assignment_id",
    )

    with pytest.raises(
        MemorySchemaError,
        match="candidate facet assignment failed",
    ):
        store.append_record_v3(
            **_v3_assignment_args(
                proposed_with_predecessor,
                "store-v3-proposal-with-predecessor",
                actor_type="system",
                actor_id="synthetic-system",
            )
        )

    superseded = dict(proposal)
    superseded.update({
        "state": "superseded",
        "origin": "model",
        "created_at": "2026-12-09T10:17:00Z",
        "supersedes": proposal["assignment_id"],
        "review": None,
    })
    superseded["assignment_id"] = logical_record_id(superseded, "assignment_id")

    with pytest.raises(
        MemorySchemaError,
        match="candidate facet assignment failed",
    ):
        store.append_record_v3(
            **_v3_assignment_args(
                superseded,
                "store-v3-superseded-unsupported",
                actor_type="system",
                actor_id="synthetic-system",
            )
        )

    assert port.head == before_head == proposed.commit_sha
    assert port.commits == before_commits == 1
    assert len(port.snapshots) == before_snapshots == 2


def test_reader_entity_and_relation_assignments_require_the_typed_logical_id() -> None:
    from sfra_memory.reader import MemoryReader

    entity_record = {
        "format": "sfra.knowledge-record.v1",
        "record_kind": "entity",
        "record_id": "sha256:" + "a" * 64,
        "body": {"entity": {"entity_id": "ent:" + "b" * 64}},
    }
    relation_record = {
        "format": "sfra.knowledge-record.v1",
        "record_kind": "relation",
        "record_id": "sha256:" + "c" * 64,
        "body": {"relation": {"relation_id": "rel:" + "d" * 64}},
    }

    def assignment(target_type: str, target_id: str) -> dict:
        return {"target": {"target_type": target_type, "target_id": target_id}}

    assert MemoryReader._assignment_targets_record(
        assignment("entity", entity_record["body"]["entity"]["entity_id"]),
        entity_record,
    )
    assert not MemoryReader._assignment_targets_record(
        assignment("entity", entity_record["record_id"]),
        entity_record,
    )
    assert MemoryReader._assignment_targets_record(
        assignment("relation", relation_record["body"]["relation"]["relation_id"]),
        relation_record,
    )
    assert not MemoryReader._assignment_targets_record(
        assignment("relation", relation_record["record_id"]),
        relation_record,
    )
    assert not MemoryReader._assignment_targets_record(
        assignment("relation", entity_record["body"]["entity"]["entity_id"]),
        entity_record,
    )
    assert not MemoryReader._assignment_targets_record(
        assignment("entity", relation_record["body"]["relation"]["relation_id"]),
        relation_record,
    )
    assert not MemoryReader._assignment_targets_record(
        assignment("entity", entity_record["body"]["entity"]["entity_id"]),
        {
            **entity_record,
            "record_kind": "relation",
        },
    )
    assert not MemoryReader._assignment_targets_record(
        assignment("relation", relation_record["body"]["relation"]["relation_id"]),
        {
            **relation_record,
            "record_kind": "entity",
        },
    )


def test_v3_full_candidate_snapshot_reconciles_all_four_catalogue_families() -> None:
    """One exact V3 snapshot must compose Knowledge, payloads and assignment lineage."""
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    _install_candidate_knowledge_schema(port)
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/full-stack/entity-a",
        "Synthetic full-stack Entity A",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/full-stack/entity-b",
        "Synthetic full-stack Entity B",
    )

    def append_knowledge(record, event_id: str, target_type: str):
        return store.append_record_v3(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-full-stack-test",
            created_at=record["created_at"],
            target_type=target_type,
        )

    entity_a_result = append_knowledge(
        entity_a,
        "v3-full-stack-entity-a",
        "entity",
    )
    entity_b_result = append_knowledge(
        entity_b,
        "v3-full-stack-entity-b",
        "entity",
    )

    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "synthetic-full-stack"},
    )
    relation["created_at"] = "2026-12-09T12:01:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")
    relation_result = append_knowledge(
        relation,
        "v3-full-stack-relation",
        "relation",
    )

    interaction = sample_interaction(
        content="Synthetic full-stack chunked Interaction " + ("i" * 600_000)
    )
    interaction["created_at"] = "2026-12-09T12:02:00Z"
    for entry in interaction["entries"]:
        entry["created_at"] = interaction["created_at"]
    interaction_entries = [dict(entry) for entry in interaction["entries"]]
    interaction_result = store.append_interaction_record_v3(
        interaction,
        event_id="v3-full-stack-interaction",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=interaction["created_at"],
    )

    source_commit = "a" * 40
    artifact_created_at = "2026-12-09T12:03:00Z"
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": artifact_created_at,
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": source_commit,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    artifact_payload = b"a" * 600_000
    artifact_result = store.append_artifact_payload_v3(
        artifact,
        artifact_payload,
        event_id="v3-full-stack-artifact",
        actor_type="system",
        actor_id="synthetic-full-stack-test",
        created_at=artifact_created_at,
    )
    artifact_snapshot = port.snapshots[artifact_result.commit_sha]
    persisted_artifact = json.loads(artifact_snapshot[artifact_result.object_path])

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-09T12:04:00Z",
    )
    assignment["target"].update({
        "target_id": artifact_result.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": source_commit,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    assignment_result = store.append_record_v3(
        **_v3_assignment_args(
            assignment,
            "v3-full-stack-artifact-assignment",
        )
    )
    final_commit = assignment_result.commit_sha
    assert [
        entity_a_result.sequence,
        entity_b_result.sequence,
        relation_result.sequence,
        interaction_result.sequence,
        artifact_result.sequence,
        assignment_result.sequence,
    ] == [1, 2, 3, 4, 5, 6]

    final_snapshot = port.snapshots[final_commit]
    event_head = json.loads(final_snapshot[EVENT_LEDGER_HEAD_PATH])
    lineage_head = json.loads(final_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    catalogue = json.loads(final_snapshot["memory/v1/catalogue/current.json"])
    assert event_head["event_count"] == 6
    assert lineage_head["event_count"] == 6
    assert lineage_head["assignment_event_count"] == 1
    assert lineage_head["event_ledger_root_sha256"] == event_head["root_sha256"]
    assert catalogue["taxonomy"]["status"] == "draft"
    assert json.loads(
        final_snapshot["memory/v1/taxonomy/core-v1.json"]
    )["status"] == "draft"

    reader = MemoryReader(port)
    registry = reader.list_entity_registry(commit_sha=final_commit)
    assert registry["memory_commit_sha"] == final_commit
    assert registry["entity_count"] == 2
    assert registry["relation_count"] == 1
    relation_list = reader.list_entity_relations(commit_sha=final_commit)
    assert relation_list["memory_commit_sha"] == final_commit
    assert relation_list["match_count"] == 1
    assert {item["record_id"] for item in relation_list["relations"]} == {
        relation_result.logical_id,
    }

    family_expectations = {
        "knowledge_records": 3,
        "interaction_records": 1,
        "computation_artifacts": 1,
        "facet_assignments": 1,
    }
    for family, expected_count in family_expectations.items():
        page = reader.read_catalogue_page(
            family,
            limit=16,
            commit_sha=final_commit,
        )
        assert page["memory_commit_sha"] == final_commit
        assert len(page["items"]) == expected_count
        assert page["next_cursor"] is None

    interaction_page = reader.read_catalogue_page(
        "interaction_records",
        limit=4,
        commit_sha=final_commit,
    )
    assert interaction_page["items"] == [interaction_result.object_sha256]
    assert reader.load_interaction_transcript(
        interaction_result.object_sha256,
        commit_sha=final_commit,
    ) == interaction_entries
    artifact_page = reader.read_catalogue_page(
        "computation_artifacts",
        limit=4,
        commit_sha=final_commit,
    )
    assert artifact_page["items"] == [artifact_result.object_sha256]
    assert reader.load_artifact_payload(
        artifact_result.object_sha256,
        commit_sha=final_commit,
    ) == artifact_payload

    query = reader.query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        families=("artifacts",),
        limit=8,
        commit_sha=final_commit,
    )
    assert query["memory_commit_sha"] == final_commit
    assert query["family_match_counts"] == {"artifacts": 1}
    assert query["total_matches"] == 1
    assert query["results"][0]["object_sha256"] == artifact_result.object_sha256
    assert query["results"][0]["facet_assignments"] == [assignment]

    interaction_record = json.loads(
        final_snapshot[interaction_result.object_path]
    )
    artifact_record = json.loads(
        final_snapshot[artifact_result.object_path]
    )
    expected_payload_parts = (
        len(interaction_record["transcript_payload"]["parts"])
        + len(artifact_record["payload"]["parts"])
    )
    audited = audit_event_ledger_stream(
        port,
        final_commit,
        page_size=2,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.commit_sha == final_commit
    assert audited.event_count == audited.verified_event_count == 6
    assert audited.event_record_file_count == 6
    assert audited.orphan_event_record_count == 0
    assert audited.payload_chunks_verified == expected_payload_parts
    assert audited.payload_chunk_file_count == expected_payload_parts
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.facet_assignment_events_verified == 1
    assert audited.facet_assignment_reference_file_count == 1
    assert audited.orphan_facet_assignment_reference_count == 0
    assert audited.catalogue_object_files_verified == 6
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 3,
        "interaction_records": 1,
        "facet_assignments": 1,
        "computation_artifacts": 1,
    }


def test_v3_store_proposes_taxonomy_atomically_and_audits_without_activation(monkeypatch) -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory import event_ledger_v3_store as event_ledger_v3_store_module

    capacity_timeline_statuses = []
    original_capacity_preflight = (
        event_ledger_v3_store_module._preflight_taxonomy_snapshot_capacity
    )

    def observe_capacity_timeline(
        candidate_store,
        commit_sha,
        *,
        expected_paths=None,
        current_taxonomy=None,
        reserve_next_snapshot=True,
    ):
        if expected_paths is not None:
            capacity_timeline_statuses.append((
                None if current_taxonomy is None else current_taxonomy.get("status"),
                reserve_next_snapshot,
            ))
        return original_capacity_preflight(
            candidate_store,
            commit_sha,
            expected_paths=expected_paths,
            current_taxonomy=current_taxonomy,
            reserve_next_snapshot=reserve_next_snapshot,
        )

    monkeypatch.setattr(
        event_ledger_v3_store_module,
        "_preflight_taxonomy_snapshot_capacity",
        observe_capacity_timeline,
    )

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal_time = "2026-12-12T16:00:00Z"

    proposal = json.loads(
        port.snapshots[port.head]["memory/v1/taxonomy/core-v1.json"]
    )
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic candidate V3 taxonomy proposal.",
        "review": None,
    })

    invalid_parent = json.loads(json.dumps(proposal))
    invalid_parent["parent_taxonomy"]["sha256"] = "sha256:" + "f" * 64
    original_head = port.head
    with pytest.raises(
        MemoryStoreError,
        match="taxonomy proposal must extend the exact current taxonomy snapshot",
    ):
        store.propose_taxonomy_v3(
            invalid_parent,
            event_id="store-v3-taxonomy-invalid-parent",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=proposal_time,
        )
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1

    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )
    assert proposed.sequence == 1
    assert proposed.idempotent_replay is False

    snapshot = port.snapshots[proposed.commit_sha]
    taxonomy_bytes = canonical_json_bytes(proposal)
    taxonomy_digest = content_digest(taxonomy_bytes)
    event = json.loads(snapshot[event_record_path(proposed.event_sha256)])
    assert event["event_type"] == "facet_taxonomy_proposed"
    assert event["actor"] == {
        "actor_type": "user",
        "actor_id": "synthetic-reviewer",
    }
    assert event["target"] == {
        "target_type": "facet_taxonomy",
        "target_id": "sfra.core@v2",
    }
    assert event["payload_sha256"] == taxonomy_digest
    assert snapshot[proposed.object_path] == taxonomy_bytes
    assert snapshot[event_payload_object_path(taxonomy_digest)] == taxonomy_bytes

    catalogue = json.loads(snapshot["memory/v1/catalogue/current.json"])
    assert catalogue["taxonomy"] == {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "path": proposed.object_path,
        "sha256": taxonomy_digest,
        "status": "review",
    }
    sidecar_head = json.loads(snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    event_head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    assert sidecar_head["event_count"] == 1
    assert sidecar_head["assignment_event_count"] == 0
    assert sidecar_head["event_ledger_root_sha256"] == event_head["root_sha256"]

    replay = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )
    assert replay.idempotent_replay is True
    assert replay.commit_sha == proposed.commit_sha
    assert replay.event_sha256 == proposed.event_sha256
    assert len(port.snapshots) == 2

    # New proposal capacity uses the writable parent; replay capacity uses
    # the terminal review snapshot without reserving another history item.
    assert capacity_timeline_statuses == [("draft", True), ("review", False)]

    interaction = store.append_record_v3(
        **_append_args(
            "store-v3-interaction-after-taxonomy-proposal",
            sample_interaction("candidate taxonomy proposal remains in review"),
        )
    )
    assert interaction.sequence == 2

    # Proposed assignments may use the exact review-state taxonomy version;
    # activation is required only before a reviewer can confirm an assignment.
    proposal_taxonomy_sha = content_digest(taxonomy_bytes)
    assignment = make_candidate_assignment(
        created_at="2026-12-12T16:01:00Z",
    )
    assignment["taxonomy"].update({
        "version": 2,
        "taxonomy_sha256": proposal_taxonomy_sha,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    assigned = store.append_record_v3(
        **_v3_assignment_args(
            assignment,
            "store-v3-proposed-assignment-on-review-taxonomy",
        )
    )
    assert assigned.sequence == 3

    final_snapshot = port.snapshots[assigned.commit_sha]
    final_sidecar = json.loads(final_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    final_event_head = json.loads(final_snapshot[EVENT_LEDGER_HEAD_PATH])
    final_catalogue = json.loads(final_snapshot["memory/v1/catalogue/current.json"])
    assert final_sidecar["event_count"] == 3
    assert final_sidecar["assignment_event_count"] == 1
    assert final_sidecar["event_ledger_root_sha256"] == final_event_head["root_sha256"]
    assert final_catalogue["taxonomy"]["status"] == "review"
    assert final_catalogue["taxonomy"]["version"] == 2

    audited = audit_event_ledger_stream(
        port,
        assigned.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 3
    assert audited.taxonomy_snapshots_verified == 2
    assert audited.taxonomy_snapshot_file_count == 2
    assert audited.facet_assignment_events_verified == 1
    assert audited.orphan_taxonomy_snapshot_count == 0
    assert audited.orphan_event_record_count == 0
    assert audited.orphan_facet_assignment_reference_count == 0
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 1,
        "computation_artifacts": 0,
    }


def test_v3_taxonomy_proposal_replans_after_competing_event_append() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    proposal_time = "2026-12-12T16:10:00Z"
    proposal = json.loads(
        port.snapshots[port.head]["memory/v1/taxonomy/core-v1.json"]
    )
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic candidate V3 taxonomy proposal after a competing append.",
        "review": None,
    })

    original_commit_files = port.commit_files
    race = {
        "pending": True,
        "interaction_result": None,
        "commit_attempts": 0,
    }

    def competing_commit_files(updates, *, expected_head, message, branch=BRANCH):
        race["commit_attempts"] += 1
        if race["pending"]:
            race["pending"] = False
            # A normal V3 interaction wins after taxonomy validation but before
            # the proposal's expected-head commit.
            race["interaction_result"] = MemoryStore(port).append_record_v3(
                **_append_args(
                    "store-v3-taxonomy-race-interaction",
                    sample_interaction("competing V3 append precedes taxonomy proposal"),
                )
            )
        return original_commit_files(
            updates,
            expected_head=expected_head,
            message=message,
            branch=branch,
        )

    port.commit_files = competing_commit_files
    proposed = MemoryStore(port).propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-race-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )

    interaction = race["interaction_result"]
    assert interaction is not None
    assert interaction.sequence == 1
    assert proposed.sequence == 2
    assert proposed.commit_sha == port.head
    assert race["commit_attempts"] == 3
    assert port.commits == 2
    assert port.force_used is False

    final_snapshot = port.snapshots[proposed.commit_sha]
    proposal_event = json.loads(
        final_snapshot[event_record_path(proposed.event_sha256)]
    )
    assert proposal_event["previous_event_sha256"] == interaction.event_sha256
    event_head = json.loads(final_snapshot[EVENT_LEDGER_HEAD_PATH])
    lineage_head = json.loads(final_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    catalogue = json.loads(final_snapshot["memory/v1/catalogue/current.json"])
    assert event_head["event_count"] == 2
    assert lineage_head["event_count"] == 2
    assert lineage_head["assignment_event_count"] == 0
    assert lineage_head["event_ledger_root_sha256"] == event_head["root_sha256"]
    assert catalogue["generation"] == 2
    assert catalogue["taxonomy"]["version"] == 2
    assert catalogue["taxonomy"]["status"] == "review"

    audited = audit_event_ledger_stream(
        port,
        proposed.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 2
    assert audited.taxonomy_snapshots_verified == 2
    assert audited.orphan_taxonomy_snapshot_count == 0
    assert audited.orphan_event_record_count == 0
    assert audited.orphan_facet_assignment_reference_count == 0


def test_v3_taxonomy_proposal_rejects_unreferenced_inventory_at_snapshot_ceiling() -> None:
    from sfra_memory.event_ledger_v3_store import _preflight_taxonomy_snapshot_capacity

    port = _candidate_port()
    _seed_v3_assignment_environment(port)
    seed_head = port.head
    store = MemoryStore(port)
    prefix = "memory/v1/taxonomy/"

    def synthetic_taxonomy_update(index: int) -> tuple[str, bytes]:
        raw = canonical_json_bytes({
            "format": "sfra.facet-taxonomy.v1",
            "schema_version": 1,
            "taxonomy_id": f"synthetic-{index}",
            "version": 1,
            "status": "review",
        })
        digest = content_digest(raw).split(":", 1)[1]
        path = f"{prefix}synthetic-{index}-v1-review-{digest}.json"
        return path, raw

    # Commit 998 synthetic prefix entries beside core-v1. The preceding
    # immutable SHA must still expose only the canonical initial snapshot.
    first_batch = dict(synthetic_taxonomy_update(index) for index in range(998))
    first_head = port.commit_files(
        first_batch,
        expected_head=seed_head,
        message="synthetic taxonomy inventory seed: 999 snapshots",
        branch=BRANCH,
    )
    assert first_head != seed_head
    assert len(tuple(port.iter_paths(seed_head, prefix))) == 1
    assert len(tuple(port.iter_paths(first_head, prefix))) == 999
    assert _preflight_taxonomy_snapshot_capacity(store, first_head) == 999

    # One more immutable file reaches the hard Auditor ceiling. The proposal
    # must fail before EventLedger, catalogue or lineage sidecar mutation.
    final_path, final_bytes = synthetic_taxonomy_update(998)
    final_head = port.commit_files(
        {final_path: final_bytes},
        expected_head=first_head,
        message="synthetic taxonomy inventory seed: 1,000 snapshots",
        branch=BRANCH,
    )
    assert final_head != first_head
    assert len(tuple(port.iter_paths(first_head, prefix))) == 999
    assert len(tuple(port.iter_paths(final_head, prefix))) == 1_000

    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    proposal_time = "2026-12-12T16:20:00Z"
    initial_raw = port.read_file(before_head, "memory/v1/taxonomy/core-v1.json")
    assert initial_raw is not None
    proposal = json.loads(initial_raw)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": content_digest(initial_raw),
        },
        "description": "Synthetic proposal against a taxonomy inventory at the hard ceiling.",
        "review": None,
    })

    with pytest.raises(
        MemoryStoreError,
        match="candidate taxonomy history has reached the 1,000 snapshot Auditor limit",
    ):
        store.propose_taxonomy_v3(
            proposal,
            event_id="store-v3-taxonomy-at-auditor-ceiling",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=proposal_time,
        )

    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots



@pytest.mark.parametrize(
    ("status", "version", "expected_count"),
    [
        ("draft", 1, 1),
        ("active", 2, 3),
        ("active", 500, 999),
    ],
)
def test_v3_taxonomy_snapshot_count_matches_auditor_timeline(status, version, expected_count) -> None:
    from sfra_memory.event_ledger_v3_store import (
        _current_taxonomy_snapshot_count_for_auditor,
    )

    assert _current_taxonomy_snapshot_count_for_auditor({
        "status": status,
        "version": version,
    }) == expected_count


@pytest.mark.parametrize(
    ("status", "version"),
    [
        ("draft", 2),
        ("review", 1),
        ("active", 1),
        ("retired", 2),
        ("active", True),
        ("active", 0),
    ],
)
def test_v3_taxonomy_snapshot_count_rejects_non_auditable_timeline(status, version) -> None:
    from sfra_memory.event_ledger_v3_store import (
        _current_taxonomy_snapshot_count_for_auditor,
    )

    with pytest.raises(ValueError):
        _current_taxonomy_snapshot_count_for_auditor({
            "status": status,
            "version": version,
        })


def test_v3_taxonomy_proposal_rejects_inventory_that_does_not_match_timeline() -> None:
    port = _candidate_port()
    _seed_v3_assignment_environment(port)
    seed_head = port.head
    store = MemoryStore(port)
    raw = canonical_json_bytes({"unreferenced": "synthetic orphan taxonomy path"})
    digest = content_digest(raw).split(":", 1)[1]
    orphan_path = (
        f"memory/v1/taxonomy/synthetic-orphan-v1-review-{digest}.json"
    )

    # Add the orphan in a new immutable descendant instead of changing the
    # tree behind the seed SHA.
    orphan_head = port.commit_files(
        {orphan_path: raw},
        expected_head=seed_head,
        message="synthetic orphan taxonomy inventory fixture",
        branch=BRANCH,
    )
    assert orphan_head != seed_head
    assert orphan_path not in port.snapshots[seed_head]
    assert orphan_path in port.snapshots[orphan_head]

    proposal_time = "2026-12-12T16:30:00Z"
    initial_raw = port.read_file(orphan_head, "memory/v1/taxonomy/core-v1.json")
    assert initial_raw is not None
    proposal = json.loads(initial_raw)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": content_digest(initial_raw),
        },
        "description": "Synthetic proposal with an unreconciled taxonomy inventory.",
        "review": None,
    })
    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(
        MemoryStoreError,
        match="candidate taxonomy snapshot inventory does not match the exact Auditor timeline",
    ):
        store.propose_taxonomy_v3(
            proposal,
            event_id="store-v3-taxonomy-unreconciled-inventory",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=proposal_time,
        )
    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots




def test_v3_taxonomy_preflight_rejects_same_count_version_status_substitution(monkeypatch) -> None:
    from sfra_memory.event_ledger_v3_store import _preflight_taxonomy_snapshot_capacity

    port = _candidate_port()
    store = MemoryStore(port)
    initial = "memory/v1/taxonomy/core-v1.json"
    valid_paths = [
        initial,
        "memory/v1/taxonomy/sfra.core-v2-review-" + ("a" * 64) + ".json",
        "memory/v1/taxonomy/sfra.core-v2-active-" + ("b" * 64) + ".json",
    ]
    current_taxonomy = {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "active",
    }
    monkeypatch.setattr(
        port,
        "iter_paths",
        lambda _commit_sha, _prefix: iter(valid_paths),
    )

    # The canonical inventory for active v2 is core-v1 + v2-review + v2-active.
    assert _preflight_taxonomy_snapshot_capacity(
        store,
        port.head,
        current_taxonomy=current_taxonomy,
    ) == 3

    # Preserve the path count and initial snapshot, but replace v2-review with
    # a canonical-looking v3-active path. Count-only preflight used to accept it.
    same_count_substitution = [
        initial,
        valid_paths[2],
        "memory/v1/taxonomy/sfra.core-v3-active-" + ("c" * 64) + ".json",
    ]
    monkeypatch.setattr(
        port,
        "iter_paths",
        lambda _commit_sha, _prefix: iter(same_count_substitution),
    )
    with pytest.raises(
        MemoryStoreError,
        match="candidate taxonomy snapshot inventory does not match the exact Auditor timeline",
    ):
        _preflight_taxonomy_snapshot_capacity(
            store,
            port.head,
            current_taxonomy=current_taxonomy,
        )

@pytest.mark.parametrize(
    ("status", "version"),
    [
        pytest.param("active", 501, id="active-v501-1001-snapshots"),
        pytest.param("review", 502, id="review-v502-1002-snapshots"),
    ],
)
def test_v3_taxonomy_preflight_bounds_expected_history_before_inventory_scan(
    monkeypatch, status, version
) -> None:
    from sfra_memory.event_ledger_v3_store import _preflight_taxonomy_snapshot_capacity

    port = _candidate_port()
    store = MemoryStore(port)

    def unexpected_inventory_scan(_commit_sha, _prefix):
        pytest.fail("over-limit taxonomy timeline must fail before inventory enumeration")

    monkeypatch.setattr(port, "iter_paths", unexpected_inventory_scan)
    with pytest.raises(
        MemoryStoreError,
        match="candidate taxonomy history has reached the 1,000 snapshot Auditor limit",
    ):
        _preflight_taxonomy_snapshot_capacity(
            store,
            port.head,
            current_taxonomy={
                "taxonomy_id": "sfra.core",
                "version": version,
                "status": status,
            },
        )


def test_v3_taxonomy_snapshot_preflight_rejects_same_count_event_reference_substitution() -> None:
    from sfra_memory.event_ledger_v3_store import (
        _preflight_taxonomy_snapshot_event_references,
    )

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal_time = "2026-12-12T16:40:00Z"
    proposal = json.loads(port.snapshots[port.head]["memory/v1/taxonomy/core-v1.json"])
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic taxonomy proposal for same-count path substitution.",
        "review": None,
    })
    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-same-count-substitution",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )

    # Preserve the issued proposal snapshot and create a distinct immutable
    # descendant whose taxonomy path count is unchanged but whose content-
    # addressed path is substituted. The EventRecord still references the
    # original path/digest and must therefore fail exact-snapshot reconciliation.
    original_snapshot = port.snapshots[proposed.commit_sha]
    original_bytes = original_snapshot[proposed.object_path]
    replacement = json.loads(original_bytes)
    replacement["description"] = "Unreferenced same-count replacement."
    replacement_bytes = canonical_json_bytes(replacement)
    replacement_digest = content_digest(replacement_bytes).split(":", 1)[1]
    replacement_path = (
        "memory/v1/taxonomy/sfra.core-v2-review-"
        f"{replacement_digest}.json"
    )
    substituted_sha = port.commit_files(
        {replacement_path: replacement_bytes},
        expected_head=proposed.commit_sha,
        message="synthetic same-count taxonomy EventRecord path substitution",
        branch=BRANCH,
        remove_paths=(proposed.object_path,),
    )
    snapshot = port.snapshots[substituted_sha]
    observed_paths = {
        path
        for path in snapshot
        if path.startswith("memory/v1/taxonomy/")
    }
    assert len(observed_paths) == 2
    assert proposed.object_path not in observed_paths
    assert replacement_path in observed_paths
    assert port.snapshots[proposed.commit_sha][proposed.object_path] == original_bytes
    assert proposed.object_path in port.snapshots[proposed.commit_sha]

    catalogue = json.loads(snapshot["memory/v1/catalogue/current.json"])
    writer = _load_v3_writer(store, substituted_sha, catalogue)
    commits_before_check = port.commits
    with pytest.raises(
        MemoryStoreError,
        match="EventRecord-referenced taxonomy snapshot is missing",
    ):
        _preflight_taxonomy_snapshot_event_references(
            store,
            substituted_sha,
            writer,
        )
    assert port.head == substituted_sha
    assert port.commits == commits_before_check
    assert len(observed_paths) == 2



def test_v3_taxonomy_event_replay_respects_public_auditor_work_page_bound(monkeypatch) -> None:
    from sfra_memory import event_ledger_v3_store
    from sfra_memory.event_ledger_v3_store import (
        _preflight_taxonomy_snapshot_event_references,
    )

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal_time = "2026-12-12T17:20:00Z"
    proposal = json.loads(port.read_file(port.head, "memory/v1/taxonomy/core-v1.json"))
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic taxonomy proposal for work-page boundary coverage.",
        "review": None,
    })
    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-work-page-boundary",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )
    catalogue = json.loads(
        port.read_file(proposed.commit_sha, "memory/v1/catalogue/current.json")
    )
    writer = _load_v3_writer(store, proposed.commit_sha, catalogue)

    # One EventRecord is one work unit for this non-resumable Store preflight.
    monkeypatch.setattr(
        event_ledger_v3_store,
        "MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION",
        1,
    )
    referenced_paths, replayed_taxonomy, replayed_path, replayed_digest = (
        _preflight_taxonomy_snapshot_event_references(
            store,
            proposed.commit_sha,
            writer,
        )
    )
    assert len(referenced_paths) == 2
    assert replayed_taxonomy["version"] == 2
    assert replayed_path == proposed.object_path
    assert replayed_digest == proposed.object_sha256

    # A two-event writer exceeds the patched one-EventRecord budget. The
    # guard must reject before any exact-commit file/EventRecord read begins.
    original_read_file = port.read_file
    read_paths = []

    def tracked_read_file(commit_sha, path):
        read_paths.append((commit_sha, path))
        return original_read_file(commit_sha, path)

    port.read_file = tracked_read_file
    over_budget_writer = SimpleNamespace(
        commit_sha=proposed.commit_sha,
        event_count=2,
    )
    with pytest.raises(
        MemoryStoreError,
        match="exceeds the public Auditor work-page limit of 1 EventRecords",
    ):
        _preflight_taxonomy_snapshot_event_references(
            store,
            proposed.commit_sha,
            over_budget_writer,
        )
    assert read_paths == []



def test_v3_taxonomy_idempotent_replay_rejects_corrupt_historical_inventory() -> None:
    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    proposal_time = "2026-12-12T19:25:00Z"
    initial_path = "memory/v1/taxonomy/core-v1.json"
    initial_bytes = port.read_file(port.head, initial_path)
    assert initial_bytes is not None
    proposal = json.loads(initial_bytes)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic proposal for idempotent historical replay validation.",
        "review": None,
    })
    event_id = "store-v3-taxonomy-idempotent-history-replay"
    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id=event_id,
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )
    assert port.read_file(proposed.commit_sha, proposed.object_path) == canonical_json_bytes(proposal)

    # Replace the canonical initial v1 path with a different canonical-looking
    # content-addressed path in a new immutable descendant. Preserve the number
    # of physical taxonomy files and keep this proposal's own snapshot/payload
    # and EventRecord untouched.
    replacement_bytes = canonical_json_bytes({
        "format": "sfra.synthetic-unreferenced-taxonomy.v1",
        "note": "same-count replacement for initial taxonomy inventory",
    })
    replacement_digest = content_digest(replacement_bytes)
    replacement_path = (
        "memory/v1/taxonomy/sfra.core-v1-draft-"
        f"{replacement_digest.split(':', 1)[1]}.json"
    )
    corrupted_commit = port.commit_files(
        {replacement_path: replacement_bytes},
        expected_head=proposed.commit_sha,
        message="synthetic descendant with same-count initial taxonomy path substitution",
        branch=BRANCH,
        remove_paths=(initial_path,),
    )
    assert corrupted_commit != proposed.commit_sha
    assert port.read_file(proposed.commit_sha, initial_path) == initial_bytes
    assert port.read_file(corrupted_commit, initial_path) is None
    assert port.read_file(corrupted_commit, replacement_path) == replacement_bytes
    assert port.read_file(corrupted_commit, proposed.object_path) == canonical_json_bytes(proposal)
    assert len(tuple(port.iter_paths(corrupted_commit, "memory/v1/taxonomy/"))) == 2

    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(
        MemoryStoreError,
        match="candidate taxonomy history is missing its canonical initial core-v1 snapshot",
    ):
        store.propose_taxonomy_v3(
            proposal,
            event_id=event_id,
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=proposal_time,
        )

    assert port.head == corrupted_commit
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


def test_v3_taxonomy_proposal_rejects_catalogue_pointer_not_matching_event_replay() -> None:
    port = _candidate_port()
    _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    seed_head = port.head
    initial_path = "memory/v1/taxonomy/core-v1.json"
    initial_bytes = port.read_file(seed_head, initial_path)
    assert initial_bytes is not None

    # Prepare a second schema-valid snapshot with the same taxonomy ID,
    # version and status but a different immutable digest/path.
    alternative = json.loads(initial_bytes)
    alternative["description"] = "Valid but unrecorded catalogue-pointer target."
    alternative_bytes = canonical_json_bytes(alternative)
    alternative_digest = content_digest(alternative_bytes)
    alternative_path = (
        "memory/v1/taxonomy/sfra.core-v1-draft-"
        f"{alternative_digest.split(':', 1)[1]}.json"
    )

    # First add the alternate immutable object, then create a descendant whose
    # only changed file is the catalogue pointer. The original seed snapshot
    # remains unchanged at its original commit.
    object_commit = port.commit_files(
        {alternative_path: alternative_bytes},
        expected_head=seed_head,
        message="synthetic unrecorded taxonomy snapshot for pointer-divergence test",
        branch=BRANCH,
    )
    catalogue = json.loads(
        port.read_file(
            object_commit,
            "memory/v1/catalogue/current.json",
        )
    )
    catalogue["taxonomy"] = {
        "taxonomy_id": alternative["taxonomy_id"],
        "version": alternative["version"],
        "path": alternative_path,
        "sha256": alternative_digest,
        "status": alternative["status"],
    }
    redirected_commit = port.commit_files(
        {
            "memory/v1/catalogue/current.json": canonical_json_bytes(catalogue),
        },
        expected_head=object_commit,
        message="synthetic catalogue taxonomy pointer redirect",
        branch=BRANCH,
    )
    assert redirected_commit != object_commit
    assert port.snapshots[redirected_commit][alternative_path] == alternative_bytes
    assert port.snapshots[seed_head][initial_path] == initial_bytes
    assert port.snapshots[seed_head]["memory/v1/catalogue/current.json"] != (
        port.snapshots[redirected_commit]["memory/v1/catalogue/current.json"]
    )

    proposal_time = "2026-12-12T17:10:00Z"
    proposal = json.loads(alternative_bytes)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": alternative["taxonomy_id"],
            "version": alternative["version"],
            "sha256": alternative_digest,
        },
        "description": "Proposal must not extend an unrecorded catalogue pointer.",
        "review": None,
    })

    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(
        MemoryStoreError,
        match="catalogue taxonomy pointer does not match the final exact EventRecord replay state",
    ):
        store.propose_taxonomy_v3(
            proposal,
            event_id="store-v3-taxonomy-pointer-diverges-from-event-replay",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=proposal_time,
        )

@pytest.mark.parametrize("assignment_target_type", ["entity", "relation"])
def test_v3_facet_assignment_idempotent_replay_rejects_corrupt_current_knowledge_target(assignment_target_type: str) -> None:
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    _install_candidate_knowledge_schema(port)

    # Make the synthetic facet applicable to Entity and Relation targets and
    # expand only the candidate assignment schema's typed target enum.
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    catalogue_path = "memory/v1/catalogue/current.json"
    assignment_schema_path = "memory/v1/schemas/facet-assignment.schema.json"
    seed_head = port.head
    taxonomy = json.loads(port.read_file(seed_head, taxonomy_path))
    facet = next(item for item in taxonomy["facets"] if item.get("facet_id") == "artifact.kind")
    facet["applies_to"] = ["artifact", "entity", "relation"]
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)

    catalogue = json.loads(port.read_file(seed_head, catalogue_path))
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    catalogue["taxonomy"]["status"] = "draft"
    assignment_schema = json.loads(port.read_file(seed_head, assignment_schema_path))
    assignment_schema["properties"]["target"]["properties"]["target_type"] = {
        "enum": ["artifact", "entity", "relation"]
    }
    environment_commit = port.commit_files(
        {
            taxonomy_path: taxonomy_bytes,
            catalogue_path: canonical_json_bytes(catalogue),
            assignment_schema_path: canonical_json_bytes(assignment_schema),
        },
        expected_head=seed_head,
        message="synthetic Entity/Relation assignment replay environment",
        branch=BRANCH,
    )

    store = MemoryStore(port)
    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        f"fixture/person/v3-assignment-replay-a-{assignment_target_type}",
        "Synthetic assignment replay Entity A",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        f"fixture/person/v3-assignment-replay-b-{assignment_target_type}",
        "Synthetic assignment replay Entity B",
    )

    def append_knowledge(record, event_id):
        return store.append_record_v3(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-assignment-replay-test",
            created_at=record["created_at"],
            target_type=record["record_kind"],
        )

    first = append_knowledge(
        entity_a,
        f"v3-assignment-replay-{assignment_target_type}-entity-a",
    )
    second = append_knowledge(
        entity_b,
        f"v3-assignment-replay-{assignment_target_type}-entity-b",
    )
    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": f"synthetic-assignment-replay-{assignment_target_type}"},
    )
    relation["created_at"] = "2026-12-12T19:40:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")
    relation_result = append_knowledge(
        relation,
        f"v3-assignment-replay-{assignment_target_type}-relation",
    )

    if assignment_target_type == "entity":
        target_id = entity_a["body"]["entity"]["entity_id"]
        target_record = entity_a
    else:
        target_id = relation["body"]["relation"]["relation_id"]
        target_record = relation

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-12T19:41:00Z",
    )
    assignment["target"].update({
        "target_type": assignment_target_type,
        "target_id": target_id,
        "content_hash": content_digest(canonical_json_bytes(target_record)),
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    assignment_event_id = f"v3-assignment-replay-{assignment_target_type}-event"
    assignment_args = _v3_assignment_args(
        assignment,
        assignment_event_id,
        actor_type="assistant",
        actor_id="synthetic-model",
    )
    appended_assignment = store.append_record_v3(**assignment_args)
    assert appended_assignment.sequence == 4
    assert appended_assignment.idempotent_replay is False
    assert port.read_file(
        appended_assignment.commit_sha,
        appended_assignment.object_path,
    ) == canonical_json_bytes(assignment)

    # Corrupt a different Entity Registry member on a new immutable descendant.
    # The assignment, its EventRecord, payload object and lineage sidecar stay
    # intact. For a Relation target the damaged Entity is an endpoint; for an
    # Entity target it is an unrelated Registry member.
    corrupt_entity = canonical_json_bytes({
        "format": "sfra.knowledge-record.v1",
        "record_kind": "entity",
        "record_id": second.logical_id,
        "body": {"entity": {
            "entity_id": entity_b["body"]["entity"]["entity_id"],
        }},
    })
    corrupted_commit = port.commit_files(
        {second.object_path: corrupt_entity},
        expected_head=appended_assignment.commit_sha,
        message="synthetic descendant with corrupt assignment knowledge target Registry",
        branch=BRANCH,
    )
    assert corrupted_commit != appended_assignment.commit_sha
    assert port.read_file(
        corrupted_commit,
        appended_assignment.object_path,
    ) == canonical_json_bytes(assignment)
    assert port.read_file(
        corrupted_commit,
        event_payload_object_path(appended_assignment.object_sha256),
    ) == canonical_json_bytes(assignment)
    assert port.read_file(
        appended_assignment.commit_sha,
        second.object_path,
    ) == canonical_json_bytes(entity_b)
    assert port.read_file(corrupted_commit, second.object_path) == corrupt_entity

    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(
        MemorySchemaError,
        match="candidate knowledge catalogue references a missing or corrupt object",
    ):
        store.append_record_v3(**assignment_args)

    assert port.head == corrupted_commit
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots
    assert first.sequence == 1
    assert second.sequence == 2
    assert relation_result.sequence == 3
    assert appended_assignment.sequence == 4
    assert environment_commit != seed_head



@pytest.mark.parametrize("assignment_target_type", ["entity", "relation"])
def test_v3_facet_assignment_idempotent_replay_rejects_missing_typed_target_in_valid_registry(
    assignment_target_type: str,
    monkeypatch,
) -> None:
    """Replay must validate typed target membership even when the Registry is otherwise valid."""
    port = _candidate_port()
    _seed_v3_assignment_environment(port)
    _install_candidate_knowledge_schema(port)

    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    catalogue_path = "memory/v1/catalogue/current.json"
    assignment_schema_path = "memory/v1/schemas/facet-assignment.schema.json"
    seed_head = port.head
    taxonomy = json.loads(port.read_file(seed_head, taxonomy_path))
    facet = next(item for item in taxonomy["facets"] if item.get("facet_id") == "artifact.kind")
    facet["applies_to"] = ["artifact", "entity", "relation"]
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)

    catalogue = json.loads(port.read_file(seed_head, catalogue_path))
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    catalogue["taxonomy"]["status"] = "draft"
    assignment_schema = json.loads(port.read_file(seed_head, assignment_schema_path))
    assignment_schema["properties"]["target"]["properties"]["target_type"] = {
        "enum": ["artifact", "entity", "relation"]
    }
    environment_commit = port.commit_files(
        {
            taxonomy_path: taxonomy_bytes,
            catalogue_path: canonical_json_bytes(catalogue),
            assignment_schema_path: canonical_json_bytes(assignment_schema),
        },
        expected_head=seed_head,
        message="synthetic valid Entity/Relation Registry with missing assignment target fixture",
        branch=BRANCH,
    )

    store = MemoryStore(port)

    def append_knowledge(record, event_id):
        return store.append_record_v3(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-assignment-missing-target-test",
            created_at=record["created_at"],
            target_type=record["record_kind"],
        )

    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        f"fixture/person/v3-assignment-missing-target-a-{assignment_target_type}",
        "Synthetic assignment missing-target Entity A",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        f"fixture/person/v3-assignment-missing-target-b-{assignment_target_type}",
        "Synthetic assignment missing-target Entity B",
    )
    entity_result_a = append_knowledge(
        entity_a,
        f"v3-assignment-missing-target-{assignment_target_type}-entity-a",
    )
    entity_result_b = append_knowledge(
        entity_b,
        f"v3-assignment-missing-target-{assignment_target_type}-entity-b",
    )
    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": f"synthetic-assignment-missing-target-{assignment_target_type}"},
    )
    relation["created_at"] = "2026-12-12T19:50:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")
    relation_result = append_knowledge(
        relation,
        f"v3-assignment-missing-target-{assignment_target_type}-relation",
    )

    existing_target_record = (
        entity_a if assignment_target_type == "entity" else relation
    )
    missing_target_id = (
        f"missing-{assignment_target_type}-target-{assignment_target_type}"
    )
    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-12T19:51:00Z",
    )
    assignment["target"].update({
        "target_type": assignment_target_type,
        "target_id": missing_target_id,
        "content_hash": content_digest(canonical_json_bytes(existing_target_record)),
        "source_commit_sha": "b" * 40,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    assignment_args = _v3_assignment_args(
        assignment,
        f"v3-assignment-missing-target-{assignment_target_type}-event",
        actor_type="assistant",
        actor_id="synthetic-model",
    )

    # Seed a historically invalid assignment while bypassing only the typed
    # target-membership check. Schema, taxonomy, lifecycle and lineage guards
    # still execute. Restore the exact validator before testing replay.
    original_registry_validator = store._validate_candidate_entity_registry_append

    def bypass_only_target_membership(
        head,
        index_pair,
        existing_count,
        incoming,
        read_exact,
        *,
        expected_target=None,
    ):
        if incoming is None and expected_target is not None:
            return None
        return original_registry_validator(
            head,
            index_pair,
            existing_count,
            incoming,
            read_exact,
            expected_target=expected_target,
        )

    monkeypatch.setattr(
        store,
        "_validate_candidate_entity_registry_append",
        bypass_only_target_membership,
    )
    appended = store.append_record_v3(**assignment_args)
    monkeypatch.setattr(
        store,
        "_validate_candidate_entity_registry_append",
        original_registry_validator,
    )

    assert appended.sequence == 4
    assert appended.idempotent_replay is False
    assert entity_result_a.sequence == 1
    assert entity_result_b.sequence == 2
    assert relation_result.sequence == 3

    exact_snapshot = port.snapshots[appended.commit_sha]
    for result in (entity_result_a, entity_result_b, relation_result):
        assert exact_snapshot[result.object_path] == port.read_file(
            appended.commit_sha,
            result.object_path,
        )
    assert exact_snapshot[appended.object_path] == canonical_json_bytes(assignment)
    assert exact_snapshot[event_payload_object_path(appended.object_sha256)] == canonical_json_bytes(assignment)

    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(
        MemorySchemaError,
        match=rf"candidate facet assignment {assignment_target_type} target is missing from the exact knowledge registry",
    ):
        store.append_record_v3(**assignment_args)

    assert port.head == appended.commit_sha
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots
    assert port.read_file(appended.commit_sha, appended.object_path) == canonical_json_bytes(assignment)
    assert port.read_file(appended.commit_sha, event_payload_object_path(appended.object_sha256)) == canonical_json_bytes(assignment)
    assert environment_commit != seed_head

def test_taxonomy_event_work_limit_rejects_before_root_or_event_record_reads() -> None:
    from sfra_memory.event_ledger import (
        EVENT_LEDGER_HEAD_PATH,
        event_ledger_root_path,
        event_record_path,
    )
    from sfra_memory.event_ledger_v3_store import (
        MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION,
        _load_v3_writer,
    )

    port = _candidate_port()
    _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    event_count = MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION + 1
    root_sha = "sha256:" + "a" * 64
    event_sha = "sha256:" + "b" * 64
    ledger_head = {
        "event_count": event_count,
        "event_id_key": "sha256:" + "c" * 64,
        "event_sha256": event_sha,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": "sha256:" + "d" * 64,
        "root_path": event_ledger_root_path(root_sha),
        "root_sha256": root_sha,
        "schema_version": 2,
        "sequence": event_count,
    }
    oversized_head = port.commit_files(
        {EVENT_LEDGER_HEAD_PATH: canonical_json_bytes(ledger_head)},
        expected_head=port.head,
        message="synthetic oversized EventLedger head for taxonomy preflight bound",
        branch=BRANCH,
    )

    blocked_reads = {
        ledger_head["root_path"],
        event_record_path(event_sha),
    }
    observed_blocked_reads = []
    original_read_file = port.read_file

    def tracked_read_file(commit_sha, path):
        if path in blocked_reads:
            observed_blocked_reads.append((commit_sha, path))
        return original_read_file(commit_sha, path)

    port.read_file = tracked_read_file
    before_commits = port.commits
    before_snapshots = len(port.snapshots)

    with pytest.raises(
        MemoryStoreError,
        match=(
            "candidate taxonomy EventLedger replay exceeds the public Auditor "
            "work-page limit"
        ),
    ):
        _load_v3_writer(
            store,
            oversized_head,
            {},
            max_event_count=MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION,
        )

    assert observed_blocked_reads == []
    assert port.head == oversized_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


def test_taxonomy_activation_preserves_every_reviewed_definition_and_value() -> None:
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_taxonomy_activation_preserves_review_snapshot,
    )

    reviewed = {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 7,
        "status": "review",
        "created_at": "2026-12-12T18:00:00Z",
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 6,
            "sha256": "sha256:" + "a" * 64,
        },
        "description": "Reviewed taxonomy proposal.",
        "review": None,
        "facets": [{
            "facet_id": "project.area",
            "parent_id": None,
            "label": "Project area",
            "definition": "The project area associated with a source node.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{
                "value_id": "project.area.core",
                "label": "Core",
                "parent_value_id": None,
            }],
            "applies_to": ["document", "node"],
            "cardinality": "many",
        }],
    }
    active = json.loads(json.dumps(reviewed))
    active["status"] = "active"
    active["review"] = {
        "reviewer": "synthetic-owner",
        "reviewed_at": "2026-12-12T18:05:00Z",
        "outcome": "approved",
    }

    # Approval is allowed to change only the status and review-decision fields.
    validate_taxonomy_activation_preserves_review_snapshot(reviewed, active)

    # Some legacy-valid reviewed snapshots omit the optional review field
    # rather than storing it as null. Activation must preserve that exact
    # field shape while adding the approval decision.
    reviewed_without_review = json.loads(json.dumps(reviewed))
    reviewed_without_review.pop("review")
    active_without_review = json.loads(json.dumps(reviewed_without_review))
    active_without_review["status"] = "active"
    active_without_review["review"] = {
        "reviewer": "synthetic-owner",
        "reviewed_at": "2026-12-12T18:05:00Z",
        "outcome": "approved",
    }
    validate_taxonomy_activation_preserves_review_snapshot(
        reviewed_without_review,
        active_without_review,
    )

    mutations = (
        lambda item: item.update({"description": "Unreviewed replacement."}),
        lambda item: item["facets"][0].update({"definition": "Changed after review."}),
        lambda item: item["facets"][0]["values"][0].update({"label": "Changed value."}),
        lambda item: item["facets"][0].update({"applies_to": ["artifact"]}),
        lambda item: item["parent_taxonomy"].update({"sha256": "sha256:" + "b" * 64}),
    )
    for mutate in mutations:
        tampered = json.loads(json.dumps(active))
        mutate(tampered)
        with pytest.raises(
            FacetValidationError,
            match="taxonomy activation changed the exact reviewed snapshot",
        ):
            validate_taxonomy_activation_preserves_review_snapshot(
                reviewed,
                tampered,
            )


def _append_synthetic_taxonomy_activation(
    store: MemoryStore,
    taxonomy: dict,
    *,
    event_id: str,
    reviewer: str,
    reviewed_at: str,
) -> str:
    from sfra_memory.event_ledger import (
        event_id_key,
        event_ledger_root_path,
        event_payload_object_path,
        event_record_path,
    )
    from sfra_memory.facet_assignment_lineage import (
        build_facet_assignment_lineage_head,
        facet_assignment_lineage_node_path,
        facet_assignment_lineage_root_path,
    )
    from sfra_memory.event_ledger_v3_store import (
        _CATALOGUE_PATH,
        _load_v3_writer,
    )

    port = store.port
    head = port.branch_head(BRANCH)
    catalogue = json.loads(port.read_file(head, _CATALOGUE_PATH))
    writer = _load_v3_writer(store, head, catalogue)
    lineage = store._load_candidate_facet_assignment_lineage(
        head,
        writer._pair,
        incoming_record_kind="facet_assignment",
    )
    assert lineage is not None

    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_digest = content_digest(taxonomy_bytes)
    taxonomy_path = (
        "memory/v1/taxonomy/"
        f"{taxonomy['taxonomy_id']}-v{taxonomy['version']}-active-"
        f"{taxonomy_digest.split(':', 1)[1]}.json"
    )
    sequence = writer.event_count + 1
    previous_event_sha = writer.tail_event_sha256
    event_metadata = {
        "taxonomy_id": taxonomy["taxonomy_id"],
        "version": taxonomy["version"],
        "status": "active",
        "taxonomy_path": taxonomy_path,
        "reviewer": reviewer,
        "reviewed_at": reviewed_at,
    }
    event = {
        "format": "sfra.memory.event.v1",
        "schema_version": 1,
        "event_id": event_id,
        "sequence": sequence,
        "event_type": "facet_taxonomy_activated",
        "created_at": reviewed_at,
        "actor": {"actor_type": "user", "actor_id": reviewer},
        "target": {
            "target_type": "facet_taxonomy",
            "target_id": f"{taxonomy['taxonomy_id']}@v{taxonomy['version']}",
        },
        "payload_sha256": taxonomy_digest,
        "previous_event_sha256": previous_event_sha,
        "metadata": event_metadata,
    }
    event_bytes = canonical_json_bytes(event)
    event_sha = content_digest(event_bytes)
    assert writer.append_event(event_id, event_sha) is True
    root_bytes = writer.root_descriptor()
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    event_head = {
        "event_count": sequence,
        "event_id_key": event_id_key(event_id),
        "event_sha256": event_sha,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": previous_event_sha,
        "root_path": root_path,
        "root_sha256": root_sha,
        "schema_version": 2,
        "sequence": sequence,
    }

    next_catalogue = dict(catalogue)
    next_catalogue["taxonomy"] = {
        "taxonomy_id": taxonomy["taxonomy_id"],
        "version": taxonomy["version"],
        "path": taxonomy_path,
        "sha256": taxonomy_digest,
        "status": "active",
    }
    next_catalogue["generation"] = sequence
    next_catalogue["event_head"] = {
        "sequence": sequence,
        "event_id": event_id,
        "event_sha256": event_sha,
    }
    next_catalogue["updated_at"] = reviewed_at

    lineage_root_bytes = lineage.root_descriptor()
    lineage_root_sha = content_digest(lineage_root_bytes)
    lineage_root_path = facet_assignment_lineage_root_path(lineage_root_sha)
    updates = dict(writer.pending_updates())
    updates.update({
        event_record_path(event_sha): event_bytes,
        event_payload_object_path(taxonomy_digest): taxonomy_bytes,
        taxonomy_path: taxonomy_bytes,
        "memory/v1/catalogue/current.json": canonical_json_bytes(next_catalogue),
        EVENT_LEDGER_HEAD_PATH: canonical_json_bytes(event_head),
        lineage_root_path: lineage_root_bytes,
    })
    updates.update({
        facet_assignment_lineage_node_path(digest): raw
        for digest, raw in lineage.created_nodes.items()
    })
    updates.update(lineage.reference_blobs)
    updates[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = (
        build_facet_assignment_lineage_head(
            event_count=sequence,
            event_ledger_root_sha256=root_sha,
            lineage_root_bytes=lineage_root_bytes,
        )
    )
    return port.commit_files(
        updates,
        expected_head=head,
        message=f"synthetic taxonomy activation {taxonomy['taxonomy_id']} v{taxonomy['version']}",
        branch=BRANCH,
    )


def test_public_auditor_and_candidate_preflight_reject_changed_taxonomy_at_activation() -> None:
    from sfra_memory.event_ledger import (
        EventLedgerStreamAuditError,
        audit_event_ledger_stream,
    )
    from sfra_memory.event_ledger_v3_store import (
        _load_v3_writer,
        _preflight_taxonomy_snapshot_event_references,
    )

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal_time = "2026-12-12T18:20:00Z"
    proposal = json.loads(
        port.read_file(port.head, "memory/v1/taxonomy/core-v1.json")
    )
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Review-approved taxonomy before activation.",
        "review": None,
    })
    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id="taxonomy-activation-exact-review-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )

    active = json.loads(json.dumps(proposal))
    active["status"] = "active"
    active["review"] = {
        "reviewer": "synthetic-reviewer",
        "reviewed_at": "2026-12-12T18:25:00Z",
        "outcome": "approved",
    }
    # This activation event is well-formed and content-addressed, but the
    # taxonomy definition was changed after the review snapshot was approved.
    active["facets"][0]["definition"] = "Unreviewed replacement definition."
    activated_sha = _append_synthetic_taxonomy_activation(
        store,
        active,
        event_id="taxonomy-activation-changed-review-content",
        reviewer="synthetic-reviewer",
        reviewed_at="2026-12-12T18:25:00Z",
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="taxonomy activation changed the exact reviewed snapshot",
    ):
        audit_event_ledger_stream(
            port,
            activated_sha,
            page_size=1,
            scan_orphan_taxonomy_snapshots=True,
        )

    catalogue = json.loads(
        port.read_file(activated_sha, "memory/v1/catalogue/current.json")
    )
    writer = _load_v3_writer(store, activated_sha, catalogue)
    with pytest.raises(
        MemoryStoreError,
        match="activated taxonomy snapshot changed the exact reviewed taxonomy",
    ):
        _preflight_taxonomy_snapshot_event_references(
            store,
            activated_sha,
            writer,
        )

    assert port.head == activated_sha
    assert port.read_file(proposed.commit_sha, proposed.object_path) == canonical_json_bytes(
        proposal
    )

def test_v3_taxonomy_preflight_accepts_exact_1000_snapshot_terminal_review_history(
    monkeypatch,
) -> None:
    from sfra_memory.event_ledger_v3_store import _preflight_taxonomy_snapshot_capacity

    port = _candidate_port()
    store = MemoryStore(port)
    paths = ["memory/v1/taxonomy/core-v1.json"]
    for version in range(2, 501):
        paths.append(
            f"memory/v1/taxonomy/sfra.core-v{version}-review-{version:064x}.json"
        )
        paths.append(
            f"memory/v1/taxonomy/sfra.core-v{version}-active-{version + 1000:064x}.json"
        )
    paths.append(
        "memory/v1/taxonomy/sfra.core-v501-review-" + ("f" * 64) + ".json"
    )
    assert len(paths) == 1000

    monkeypatch.setattr(
        port,
        "iter_paths",
        lambda _commit_sha, _prefix: iter(paths),
    )
    assert _preflight_taxonomy_snapshot_capacity(
        store,
        port.head,
        current_taxonomy={
            "taxonomy_id": "sfra.core",
            "version": 501,
            "status": "review",
        },
        reserve_next_snapshot=False,
    ) == 1000

def test_v3_taxonomy_preflight_reconciles_review_v2_and_review_vN_identity_sets(monkeypatch) -> None:
    from sfra_memory.event_ledger_v3_store import _preflight_taxonomy_snapshot_capacity

    port = _candidate_port()
    store = MemoryStore(port)
    initial = "memory/v1/taxonomy/core-v1.json"
    review_v2 = "memory/v1/taxonomy/sfra.core-v2-review-" + ("a" * 64) + ".json"
    active_v2 = "memory/v1/taxonomy/sfra.core-v2-active-" + ("b" * 64) + ".json"
    review_v3 = "memory/v1/taxonomy/sfra.core-v3-review-" + ("c" * 64) + ".json"

    review_v2_paths = [initial, review_v2]
    monkeypatch.setattr(
        port,
        "iter_paths",
        lambda _commit_sha, _prefix: iter(review_v2_paths),
    )
    assert _preflight_taxonomy_snapshot_capacity(
        store,
        port.head,
        current_taxonomy={
            "taxonomy_id": "sfra.core",
            "version": 2,
            "status": "review",
        },
        reserve_next_snapshot=False,
    ) == 2

    review_v3_paths = [initial, review_v2, active_v2, review_v3]
    monkeypatch.setattr(
        port,
        "iter_paths",
        lambda _commit_sha, _prefix: iter(review_v3_paths),
    )
    review_v3 = {
        "taxonomy_id": "sfra.core",
        "version": 3,
        "status": "review",
    }
    assert _preflight_taxonomy_snapshot_capacity(
        store,
        port.head,
        current_taxonomy=review_v3,
        reserve_next_snapshot=False,
    ) == 4

    # A same-count active-v3 substitution is not the final review-v3 state.
    same_count_substitution = [
        initial,
        review_v2,
        active_v2,
        "memory/v1/taxonomy/sfra.core-v3-active-" + ("d" * 64) + ".json",
    ]
    monkeypatch.setattr(
        port,
        "iter_paths",
        lambda _commit_sha, _prefix: iter(same_count_substitution),
    )
    with pytest.raises(
        MemoryStoreError,
        match="candidate taxonomy snapshot inventory does not match the exact Auditor timeline",
    ):
        _preflight_taxonomy_snapshot_capacity(
            store,
            port.head,
            current_taxonomy=review_v3,
            reserve_next_snapshot=False,
        )

def test_v3_taxonomy_idempotent_replay_reconciles_review_timeline(monkeypatch) -> None:
    from sfra_memory import event_ledger_v3_store as event_ledger_v3_store_module

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal_time = "2026-12-12T19:35:00Z"
    proposal = json.loads(
        port.read_file(port.head, "memory/v1/taxonomy/core-v1.json")
    )
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Review-state timeline for idempotent Store replay.",
        "review": None,
    })

    observed_timeline_calls = []
    original_capacity_preflight = (
        event_ledger_v3_store_module._preflight_taxonomy_snapshot_capacity
    )

    def observe_capacity_preflight(
        candidate_store,
        commit_sha,
        *,
        expected_paths=None,
        current_taxonomy=None,
        reserve_next_snapshot=True,
    ):
        if expected_paths is not None:
            observed_timeline_calls.append((
                None if current_taxonomy is None else current_taxonomy.get("status"),
                reserve_next_snapshot,
            ))
        return original_capacity_preflight(
            candidate_store,
            commit_sha,
            expected_paths=expected_paths,
            current_taxonomy=current_taxonomy,
            reserve_next_snapshot=reserve_next_snapshot,
        )

    monkeypatch.setattr(
        event_ledger_v3_store_module,
        "_preflight_taxonomy_snapshot_capacity",
        observe_capacity_preflight,
    )

    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-review-idempotent-timeline",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )
    replay = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-review-idempotent-timeline",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )

    assert proposed.idempotent_replay is False
    assert replay.idempotent_replay is True
    assert replay.commit_sha == proposed.commit_sha
    assert port.commits == 1
    assert len(port.snapshots) == 2
    assert observed_timeline_calls == [("draft", True), ("review", False)]

def test_v3_taxonomy_review_replay_at_auditor_ceiling_does_not_reserve_next_snapshot(
    monkeypatch,
) -> None:
    from sfra_memory.event_ledger_v3_store import (
        MAX_TAXONOMY_SNAPSHOTS,
        _preflight_taxonomy_snapshot_capacity,
    )

    port = _candidate_port()
    store = MemoryStore(port)
    taxonomy_paths = {"memory/v1/taxonomy/core-v1.json"}
    for version in range(2, 501):
        taxonomy_paths.add(
            f"memory/v1/taxonomy/sfra.core-v{version}-review-" + ("a" * 64) + ".json"
        )
        taxonomy_paths.add(
            f"memory/v1/taxonomy/sfra.core-v{version}-active-" + ("b" * 64) + ".json"
        )
    taxonomy_paths.add(
        "memory/v1/taxonomy/sfra.core-v501-review-" + ("c" * 64) + ".json"
    )
    assert len(taxonomy_paths) == MAX_TAXONOMY_SNAPSHOTS

    current_taxonomy = {
        "taxonomy_id": "sfra.core",
        "version": 501,
        "status": "review",
    }
    monkeypatch.setattr(
        port,
        "iter_paths",
        lambda _commit_sha, _prefix: iter(sorted(taxonomy_paths)),
    )

    # A replay adds no new snapshot, so the exact 1,000-item history is valid.
    assert _preflight_taxonomy_snapshot_capacity(
        store,
        port.head,
        expected_paths=taxonomy_paths,
        current_taxonomy=current_taxonomy,
        reserve_next_snapshot=False,
    ) == MAX_TAXONOMY_SNAPSHOTS

    def unexpected_inventory_scan(_commit_sha, _prefix):
        pytest.fail("a new proposal at the snapshot ceiling must fail before inventory scan")

    monkeypatch.setattr(port, "iter_paths", unexpected_inventory_scan)
    with pytest.raises(
        MemoryStoreError,
        match="candidate taxonomy history has reached the 1,000 snapshot Auditor limit",
    ):
        _preflight_taxonomy_snapshot_capacity(
            store,
            port.head,
            expected_paths=taxonomy_paths,
            current_taxonomy=current_taxonomy,
            reserve_next_snapshot=True,
        )


def test_v3_taxonomy_proposal_preflights_the_auditor_snapshot_ceiling_including_initial() -> None:
    from sfra_memory.event_ledger_v3_store import _preflight_taxonomy_snapshot_capacity

    port = _candidate_port()
    _seed_v3_assignment_environment(port)
    seed_head = port.head
    store = MemoryStore(port)
    prefix = "memory/v1/taxonomy/"

    def synthetic_taxonomy_update(index: int) -> tuple[str, bytes]:
        raw = canonical_json_bytes({
            "format": "sfra.facet-taxonomy.v1",
            "schema_version": 1,
            "taxonomy_id": f"synthetic-{index}",
            "version": 1,
            "status": "review",
        })
        digest = content_digest(raw).split(":", 1)[1]
        path = f"{prefix}synthetic-{index}-v1-review-{digest}.json"
        return path, raw

    # Commit 998 synthetic prefix entries beside core-v1. The preceding
    # immutable SHA must still expose only the canonical initial snapshot.
    first_batch = dict(synthetic_taxonomy_update(index) for index in range(998))
    first_head = port.commit_files(
        first_batch,
        expected_head=seed_head,
        message="synthetic taxonomy inventory seed: 999 snapshots",
        branch=BRANCH,
    )
    assert first_head != seed_head
    assert len(tuple(port.iter_paths(seed_head, prefix))) == 1
    assert len(tuple(port.iter_paths(first_head, prefix))) == 999
    assert _preflight_taxonomy_snapshot_capacity(store, first_head) == 999

    # One more immutable file reaches the hard Auditor ceiling. The proposal
    # must fail before EventLedger, catalogue or lineage sidecar mutation.
    final_path, final_bytes = synthetic_taxonomy_update(998)
    final_head = port.commit_files(
        {final_path: final_bytes},
        expected_head=first_head,
        message="synthetic taxonomy inventory seed: 1,000 snapshots",
        branch=BRANCH,
    )
    assert final_head != first_head
    assert len(tuple(port.iter_paths(first_head, prefix))) == 999
    assert len(tuple(port.iter_paths(final_head, prefix))) == 1_000

    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    proposal_time = "2026-12-12T16:20:00Z"
    initial_raw = port.read_file(before_head, "memory/v1/taxonomy/core-v1.json")
    assert initial_raw is not None
    proposal = json.loads(initial_raw)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": content_digest(initial_raw),
        },
        "description": "Synthetic proposal against a taxonomy inventory at the hard ceiling.",
        "review": None,
    })

    with pytest.raises(
        MemoryStoreError,
        match="candidate taxonomy history has reached the 1,000 snapshot Auditor limit",
    ):
        store.propose_taxonomy_v3(
            proposal,
            event_id="store-v3-taxonomy-at-auditor-ceiling",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=proposal_time,
        )

    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


def test_v3_taxonomy_proposal_rejects_full_physical_inventory_before_commit() -> None:
    from sfra_memory.event_ledger_v3_store import _preflight_taxonomy_snapshot_capacity

    port = _candidate_port()
    _seed_v3_assignment_environment(port)
    seed_head = port.head
    store = MemoryStore(port)
    prefix = "memory/v1/taxonomy/"

    def synthetic_taxonomy_update(index: int) -> tuple[str, bytes]:
        raw = canonical_json_bytes({
            "format": "sfra.facet-taxonomy.v1",
            "schema_version": 1,
            "taxonomy_id": f"synthetic-{index}",
            "version": 1,
            "status": "review",
        })
        digest = content_digest(raw).split(":", 1)[1]
        path = f"{prefix}synthetic-{index}-v1-review-{digest}.json"
        return path, raw

    # Build an immutable exact prefix with the canonical core-v1 snapshot and
    # 998 additional physical taxonomy files: 999 total paths.
    first_batch = dict(synthetic_taxonomy_update(index) for index in range(998))
    first_head = port.commit_files(
        first_batch,
        expected_head=seed_head,
        message="synthetic taxonomy inventory seed: 999 snapshots",
        branch=BRANCH,
    )
    assert first_head != seed_head
    assert len(tuple(port.iter_paths(seed_head, prefix))) == 1
    assert len(tuple(port.iter_paths(first_head, prefix))) == 999
    assert _preflight_taxonomy_snapshot_capacity(store, first_head) == 999

    # One more immutable path fills the physical 1,000-item Auditor ceiling.
    final_path, final_bytes = synthetic_taxonomy_update(998)
    final_head = port.commit_files(
        {final_path: final_bytes},
        expected_head=first_head,
        message="synthetic taxonomy inventory seed: 1,000 snapshots",
        branch=BRANCH,
    )
    assert final_head != first_head
    assert len(tuple(port.iter_paths(first_head, prefix))) == 999
    assert len(tuple(port.iter_paths(final_head, prefix))) == 1_000

    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    proposal_time = "2026-12-12T20:20:00Z"
    initial_raw = port.read_file(
        before_head,
        "memory/v1/taxonomy/core-v1.json",
    )
    assert initial_raw is not None
    proposal = json.loads(initial_raw)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": content_digest(initial_raw),
        },
        "description": "Synthetic proposal against a physically full taxonomy inventory.",
        "review": None,
    })

    with pytest.raises(
        MemoryStoreError,
        match="candidate taxonomy history has reached the 1,000 snapshot Auditor limit",
    ):
        store.propose_taxonomy_v3(
            proposal,
            event_id="store-v3-taxonomy-physical-inventory-ceiling",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=proposal_time,
        )

    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots
    assert port.read_file(before_head, "memory/v1/taxonomy/core-v1.json") == initial_raw


def test_v3_taxonomy_proposal_rejects_same_count_history_substitution_before_commit() -> None:
    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    proposal_time = "2026-12-12T18:40:00Z"
    initial_taxonomy = json.loads(
        port.read_file(port.head, "memory/v1/taxonomy/core-v1.json")
    )
    proposal = dict(initial_taxonomy)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": initial_taxonomy["taxonomy_id"],
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic v2 proposal for public Store inventory reconciliation.",
        "review": None,
    })
    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-api-substitution-v2-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )
    review_bytes = port.read_file(proposed.commit_sha, proposed.object_path)
    assert review_bytes == canonical_json_bytes(proposal)

    active_time = "2026-12-12T18:45:00Z"
    active_taxonomy = dict(proposal)
    active_taxonomy.update({
        "status": "active",
        "review": {
            "reviewer": "synthetic-reviewer",
            "reviewed_at": active_time,
            "outcome": "approved",
        },
    })
    active_path = (
        "memory/v1/taxonomy/sfra.core-v2-active-"
        f"{content_digest(canonical_json_bytes(active_taxonomy)).split(':', 1)[1]}.json"
    )
    active_commit = _append_synthetic_taxonomy_activation(
        store,
        active_taxonomy,
        event_id="store-v3-taxonomy-api-substitution-v2-activation",
        reviewer="synthetic-reviewer",
        reviewed_at=active_time,
    )
    active_bytes = port.read_file(active_commit, active_path)
    assert active_bytes == canonical_json_bytes(active_taxonomy)

    # Replace the historical v2 review snapshot with a different, unreferenced
    # content-addressed file while preserving the number of taxonomy files.
    replacement = json.loads(review_bytes)
    replacement["description"] = "Unreferenced same-count historical replacement."
    replacement_bytes = canonical_json_bytes(replacement)
    replacement_path = (
        "memory/v1/taxonomy/sfra.core-v2-review-"
        f"{content_digest(replacement_bytes).split(':', 1)[1]}.json"
    )
    corrupted_commit = port.commit_files(
        {replacement_path: replacement_bytes},
        expected_head=active_commit,
        message="synthetic same-count taxonomy history replacement",
        branch=BRANCH,
        remove_paths=(proposed.object_path,),
    )
    historical_paths = tuple(
        port.iter_paths(corrupted_commit, "memory/v1/taxonomy/")
    )
    assert len(historical_paths) == 3
    assert proposed.object_path not in historical_paths
    assert replacement_path in historical_paths
    assert port.read_file(proposed.commit_sha, proposed.object_path) == review_bytes
    assert port.read_file(active_commit, proposed.object_path) == review_bytes
    assert port.read_file(corrupted_commit, proposed.object_path) is None

    # A new proposal must replay the historical EventRecords and reject the
    # missing referenced review snapshot, even though the path count still
    # matches the valid v1 -> v2-review -> v2-active timeline.
    next_time = "2026-12-12T18:50:00Z"
    next_proposal = dict(active_taxonomy)
    next_proposal.update({
        "version": 3,
        "status": "review",
        "created_at": next_time,
        "parent_taxonomy": {
            "taxonomy_id": active_taxonomy["taxonomy_id"],
            "version": active_taxonomy["version"],
            "sha256": content_digest(active_bytes),
        },
        "description": "This proposal must fail on the damaged historical prefix.",
        "review": None,
    })

    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(
        MemoryStoreError,
        match="EventRecord-referenced taxonomy snapshot is missing",
    ):
        store.propose_taxonomy_v3(
            next_proposal,
            event_id="store-v3-taxonomy-api-substitution-v3-reject",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=next_time,
        )

    assert port.head == corrupted_commit
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


def test_v3_taxonomy_proposal_rejects_missing_event_payload_blob_through_public_store_api() -> None:
    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    proposal_time = "2026-12-12T18:40:00Z"
    initial_taxonomy = json.loads(
        port.read_file(port.head, "memory/v1/taxonomy/core-v1.json")
    )
    proposal = dict(initial_taxonomy)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": initial_taxonomy["taxonomy_id"],
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic v2 proposal for event payload integrity.",
        "review": None,
    })
    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-payload-integrity-v2-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )
    review_bytes = port.read_file(proposed.commit_sha, proposed.object_path)
    assert review_bytes == canonical_json_bytes(proposal)
    event_payload_path = event_payload_object_path(proposed.object_sha256)
    event_payload_bytes = port.read_file(proposed.commit_sha, event_payload_path)
    assert event_payload_bytes == review_bytes

    active_time = "2026-12-12T18:45:00Z"
    active_taxonomy = dict(proposal)
    active_taxonomy.update({
        "status": "active",
        "review": {
            "reviewer": "synthetic-reviewer",
            "reviewed_at": active_time,
            "outcome": "approved",
        },
    })
    active_path = (
        "memory/v1/taxonomy/sfra.core-v2-active-"
        f"{content_digest(canonical_json_bytes(active_taxonomy)).split(':', 1)[1]}.json"
    )
    active_commit = _append_synthetic_taxonomy_activation(
        store,
        active_taxonomy,
        event_id="store-v3-taxonomy-payload-integrity-v2-activation",
        reviewer="synthetic-reviewer",
        reviewed_at=active_time,
    )
    active_bytes = port.read_file(active_commit, active_path)
    assert active_bytes == canonical_json_bytes(active_taxonomy)
    assert port.read_file(active_commit, event_payload_path) == event_payload_bytes

    # Delete only the EventRecord payload object in a new immutable descendant.
    # The canonical taxonomy snapshot and physical taxonomy path count remain
    # intact, so the public Store preflight must detect the missing second copy.
    corrupted_commit = port.commit_files(
        {},
        expected_head=active_commit,
        message="synthetic taxonomy EventRecord payload object removal",
        branch=BRANCH,
        remove_paths=(event_payload_path,),
    )
    taxonomy_paths = tuple(
        port.iter_paths(corrupted_commit, "memory/v1/taxonomy/")
    )
    assert len(taxonomy_paths) == 3
    assert proposed.object_path in taxonomy_paths
    assert port.read_file(corrupted_commit, proposed.object_path) == review_bytes
    assert port.read_file(corrupted_commit, event_payload_path) is None
    assert port.read_file(proposed.commit_sha, event_payload_path) == event_payload_bytes
    assert port.read_file(active_commit, event_payload_path) == event_payload_bytes

    next_time = "2026-12-12T18:50:00Z"
    next_proposal = dict(active_taxonomy)
    next_proposal.update({
        "version": 3,
        "status": "review",
        "created_at": next_time,
        "parent_taxonomy": {
            "taxonomy_id": active_taxonomy["taxonomy_id"],
            "version": active_taxonomy["version"],
            "sha256": content_digest(active_bytes),
        },
        "description": "This proposal must fail on the missing EventRecord payload object.",
        "review": None,
    })

    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(
        MemoryStoreError,
        match="EventRecord-referenced taxonomy snapshot is missing, corrupt or inconsistent with its payload object",
    ):
        store.propose_taxonomy_v3(
            next_proposal,
            event_id="store-v3-taxonomy-payload-integrity-v3-reject",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=next_time,
        )

    assert port.head == corrupted_commit
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


def test_v3_knowledge_store_round_trips_public_entity_registry_reader_at_exact_commit() -> None:
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)

    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-registry-reader-a",
        "Synthetic V3 Person A",
        aliases=[{"value": "A. Example", "kind": "short", "language": "en"}],
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-registry-reader-b",
        "Synthetic V3 Person B",
    )

    def append_knowledge(record, event_id):
        return store.append_record_v3(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-v3-registry-test",
            created_at=record["created_at"],
            target_type=record["record_kind"],
        )

    first = append_knowledge(entity_a, "store-v3-registry-reader-entity-a")
    second = append_knowledge(entity_b, "store-v3-registry-reader-entity-b")

    entity_a_revision = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-registry-reader-a",
        "Synthetic V3 Person A revised",
        aliases=[
            {"value": "A. Example", "kind": "short", "language": "en"},
            {"value": "Synthetic V3 Person A", "kind": "former", "language": "en"},
        ],
        supersedes=entity_a["record_id"],
    )
    entity_a_revision["created_at"] = "2026-12-12T18:55:00Z"
    entity_a_revision["record_id"] = logical_record_id(
        entity_a_revision,
        "record_id",
    )
    revised = append_knowledge(
        entity_a_revision,
        "store-v3-registry-reader-entity-a-revision",
    )

    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "synthetic-v3-registry-reader"},
    )
    relation["created_at"] = "2026-12-12T18:56:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")
    appended_relation = append_knowledge(
        relation,
        "store-v3-registry-reader-relation",
    )
    assert (first.sequence, second.sequence, revised.sequence, appended_relation.sequence) == (
        1,
        2,
        3,
        4,
    )

    reader = MemoryReader(port)
    registry = reader.list_entity_registry(commit_sha=appended_relation.commit_sha)
    assert registry["memory_commit_sha"] == appended_relation.commit_sha
    assert registry["entity_count"] == 2
    assert registry["relation_count"] == 1
    selected_a = next(
        item
        for item in registry["entities"]
        if item["entity_id"] == entity_a["body"]["entity"]["entity_id"]
    )
    assert selected_a["record_id"] == entity_a_revision["record_id"]
    assert selected_a["object_sha256"] == revised.object_sha256
    assert selected_a["entity"]["preferred_label"] == "Synthetic V3 Person A revised"

    exact_resolution = reader.resolve_entity(
        entity_a["body"]["entity"]["entity_id"],
        commit_sha=appended_relation.commit_sha,
    )
    assert exact_resolution["memory_commit_sha"] == appended_relation.commit_sha
    assert exact_resolution["status"] == "resolved"
    assert exact_resolution["candidates"][0]["record_id"] == entity_a_revision["record_id"]

    alias_resolution = reader.resolve_entity(
        "A. Example",
        namespace="sfra",
        language="en",
        commit_sha=appended_relation.commit_sha,
    )
    assert alias_resolution["memory_commit_sha"] == appended_relation.commit_sha
    assert alias_resolution["status"] == "resolved"
    assert alias_resolution["match_count"] == 1
    assert alias_resolution["candidates"][0]["entity_id"] == entity_a["body"]["entity"]["entity_id"]

    outgoing = reader.list_entity_relations(
        entity_a["body"]["entity"]["entity_id"],
        direction="outgoing",
        commit_sha=appended_relation.commit_sha,
    )
    incoming = reader.list_entity_relations(
        entity_b["body"]["entity"]["entity_id"],
        direction="incoming",
        commit_sha=appended_relation.commit_sha,
    )
    assert outgoing["memory_commit_sha"] == appended_relation.commit_sha
    assert incoming["memory_commit_sha"] == appended_relation.commit_sha
    assert outgoing["match_count"] == incoming["match_count"] == 1
    assert outgoing["relations"][0]["relation_id"] == relation["body"]["relation"]["relation_id"]
    assert outgoing["relations"][0]["source"]["entity_id"] == entity_a["body"]["entity"]["entity_id"]
    assert outgoing["relations"][0]["target"]["entity_id"] == entity_b["body"]["entity"]["entity_id"]
    assert incoming["relations"][0]["record_id"] == appended_relation.logical_id

    # Pinning the earlier exact commit must not expose later revisions or links.
    earlier_registry = reader.list_entity_registry(commit_sha=second.commit_sha)
    assert earlier_registry["memory_commit_sha"] == second.commit_sha
    assert earlier_registry["entity_count"] == 2
    assert earlier_registry["relation_count"] == 0
    earlier_a = next(
        item
        for item in earlier_registry["entities"]
        if item["entity_id"] == entity_a["body"]["entity"]["entity_id"]
    )
    assert earlier_a["record_id"] == entity_a["record_id"]
    assert earlier_a["entity"]["preferred_label"] == "Synthetic V3 Person A"


def test_v3_entity_registry_reader_hydrates_v3_entity_and_relation_assignments() -> None:
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    _install_candidate_knowledge_schema(port)

    # The synthetic fixture deliberately makes one controlled facet applicable
    # to all three tested target families. Only the target identity differs.
    # Publish these fixture-only schema/catalogue edits as a new immutable
    # descendant instead of mutating bytes behind an already-issued commit SHA.
    fixture_base = port.head
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    original_taxonomy_bytes = port.read_file(fixture_base, taxonomy_path)
    assert original_taxonomy_bytes is not None
    taxonomy = json.loads(original_taxonomy_bytes)
    facet = next(item for item in taxonomy["facets"] if item.get("facet_id") == "artifact.kind")
    facet["applies_to"] = ["artifact", "entity", "relation"]
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)

    catalogue_path = "memory/v1/catalogue/current.json"
    original_catalogue_bytes = port.read_file(fixture_base, catalogue_path)
    assert original_catalogue_bytes is not None
    catalogue = json.loads(original_catalogue_bytes)
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    catalogue["taxonomy"]["status"] = "draft"

    assignment_schema_path = "memory/v1/schemas/facet-assignment.schema.json"
    original_assignment_schema_bytes = port.read_file(fixture_base, assignment_schema_path)
    assert original_assignment_schema_bytes is not None
    assignment_schema = json.loads(original_assignment_schema_bytes)
    assignment_schema["properties"]["target"]["properties"]["target_type"] = {
        "enum": ["artifact", "entity", "relation"]
    }

    fixture_commit = port.commit_files(
        {
            taxonomy_path: taxonomy_bytes,
            catalogue_path: canonical_json_bytes(catalogue),
            assignment_schema_path: canonical_json_bytes(assignment_schema),
        },
        expected_head=fixture_base,
        message="synthetic descendant with Entity/Relation assignment fixture schema",
        branch=BRANCH,
    )
    assert fixture_commit != fixture_base
    assert port.read_file(fixture_base, taxonomy_path) == original_taxonomy_bytes
    assert port.read_file(fixture_base, catalogue_path) == original_catalogue_bytes
    assert port.read_file(fixture_base, assignment_schema_path) == original_assignment_schema_bytes
    assert port.read_file(fixture_commit, taxonomy_path) == taxonomy_bytes
    assert json.loads(port.read_file(fixture_commit, catalogue_path))["taxonomy"]["sha256"] == taxonomy_sha
    assert json.loads(port.read_file(fixture_commit, assignment_schema_path))["properties"]["target"]["properties"]["target_type"]["enum"] == [
        "artifact",
        "entity",
        "relation",
    ]

    store = MemoryStore(port)
    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-registry-assignment-a",
        "Synthetic assignment target A",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/v3-registry-assignment-b",
        "Synthetic assignment target B",
    )

    def append_knowledge(record, event_id):
        return store.append_record_v3(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-v3-registry-assignment-test",
            created_at=record["created_at"],
            target_type=record["record_kind"],
        )

    first = append_knowledge(entity_a, "store-v3-registry-assignment-entity-a")
    second = append_knowledge(entity_b, "store-v3-registry-assignment-entity-b")
    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "synthetic-v3-registry-assignment"},
    )
    relation["created_at"] = "2026-12-12T19:00:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")
    appended_relation = append_knowledge(
        relation,
        "store-v3-registry-assignment-relation",
    )

    entity_assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-12T19:01:00Z",
    )
    entity_assignment["target"].update({
        "target_type": "entity",
        "target_id": entity_a["body"]["entity"]["entity_id"],
        "content_hash": content_digest(canonical_json_bytes(entity_a)),
    })
    entity_assignment["assignment_id"] = logical_record_id(
        entity_assignment,
        "assignment_id",
    )
    appended_entity_assignment = store.append_record_v3(
        **_v3_assignment_args(
            entity_assignment,
            "store-v3-registry-assignment-entity",
        )
    )

    relation_assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-12T19:02:00Z",
    )
    relation_assignment["target"].update({
        "target_type": "relation",
        "target_id": relation["body"]["relation"]["relation_id"],
        "content_hash": content_digest(canonical_json_bytes(relation)),
    })
    relation_assignment["assignment_id"] = logical_record_id(
        relation_assignment,
        "assignment_id",
    )
    appended_relation_assignment = store.append_record_v3(
        **_v3_assignment_args(
            relation_assignment,
            "store-v3-registry-assignment-relation-facet-assignment",
        )
    )

    reader = MemoryReader(port)
    registry = reader.list_entity_registry(
        commit_sha=appended_relation_assignment.commit_sha,
    )
    assert registry["memory_commit_sha"] == appended_relation_assignment.commit_sha
    assert registry["entity_count"] == 2
    assert registry["relation_count"] == 1
    selected_entity = next(
        item
        for item in registry["entities"]
        if item["entity_id"] == entity_a["body"]["entity"]["entity_id"]
    )
    assert selected_entity["facet_assignments"] == [entity_assignment]

    relation_results = reader.list_entity_relations(
        entity_a["body"]["entity"]["entity_id"],
        direction="outgoing",
        commit_sha=appended_relation_assignment.commit_sha,
    )
    assert relation_results["memory_commit_sha"] == appended_relation_assignment.commit_sha
    assert relation_results["match_count"] == 1
    selected_relation = relation_results["relations"][0]
    assert selected_relation["relation_id"] == relation["body"]["relation"]["relation_id"]
    assert selected_relation["facet_assignments"] == [relation_assignment]

    # The commit before either assignment exposes neither assignment.
    pre_assignment_registry = reader.list_entity_registry(
        commit_sha=appended_relation.commit_sha,
    )
    assert pre_assignment_registry["memory_commit_sha"] == appended_relation.commit_sha
    assert all(not item["facet_assignments"] for item in pre_assignment_registry["entities"])
    pre_assignment_relations = reader.list_entity_relations(
        entity_a["body"]["entity"]["entity_id"],
        direction="outgoing",
        commit_sha=appended_relation.commit_sha,
    )
    assert pre_assignment_relations["relations"][0]["facet_assignments"] == []
    assert appended_entity_assignment.sequence == appended_relation.sequence + 1
    assert appended_relation_assignment.sequence == appended_entity_assignment.sequence + 1
    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        appended_relation_assignment.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.commit_sha == appended_relation_assignment.commit_sha
    assert audited.event_count == audited.verified_event_count == 5
    assert audited.facet_assignment_events_verified == 2
    assert audited.facet_assignment_reference_file_count == 2
    assert audited.orphan_facet_assignment_reference_count == 0
    assert audited.orphan_event_record_count == 0
    assert audited.catalogue_object_files_verified == 5
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 3,
        "interaction_records": 0,
        "facet_assignments": 2,
        "computation_artifacts": 0,
    }
    assert first.sequence == 1
    assert second.sequence == 2
