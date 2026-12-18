import hashlib
import json
from typing import Any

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
    cardinality_group_key_for_assignment,
)
from sfra_memory.payload_chunk_manifest import (
    PayloadChunkManifestError,
    PayloadChunkManifestPart,
    build_payload_chunk_manifest_v2,
    parse_payload_chunk_manifest,
    verify_payload_chunk_manifest,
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


def _chunked_interaction_from_entries(entries):
    record = sample_interaction(content="")
    transcript_bytes = canonical_json_bytes(entries)
    digest = content_digest(transcript_bytes)
    part_path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
    part = PayloadChunkManifestPart(
        path=part_path,
        sha256=digest,
        byte_size=len(transcript_bytes),
        path_scheme=SHA256_PREFIX_2_V1,
    )
    record["entries"] = []
    record["transcript_payload"] = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type="application/vnd.sfra.interaction-entries+json",
        sha256=digest,
        byte_size=len(transcript_bytes),
        parts=[part],
        expected_media_type="application/vnd.sfra.interaction-entries+json",
    )
    return record, {part_path: transcript_bytes}



def test_payload_chunk_verification_rejects_bytes_subclass_that_underreports_size() -> None:
    class LyingBytes(bytes):
        def __len__(self):
            return 1

    payload_bytes = b"synthetic artifact payload"
    payload = LyingBytes(payload_bytes)
    digest = content_digest(payload_bytes)
    path = payload_chunk_path("artifacts", digest, SHA256_PREFIX_2_V1)
    manifest = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=digest,
        byte_size=1,
        parts=[
            PayloadChunkManifestPart(
                path=path,
                sha256=digest,
                byte_size=1,
                path_scheme=SHA256_PREFIX_2_V1,
            )
        ],
    )
    parsed = parse_payload_chunk_manifest(
        manifest,
        namespace="artifacts",
        expected_media_type="application/octet-stream",
    )

    with pytest.raises(
        PayloadChunkManifestError,
        match="payload chunk bytes are missing, corrupt or inconsistent with the manifest",
    ):
        verify_payload_chunk_manifest(
            parsed,
            read_part=lambda _part: payload,
        )


def test_v3_streaming_canonical_encoder_matches_canonical_json_bytes():
    from sfra_memory import store as store_module

    class MisleadingString(str):
        def __iter__(self):
            yield from "not-the-underlying-string"

    class MisleadingInt(int):
        def __str__(self):
            return "999999"

    value = [
        {
            "content": 'quotes " slash \\ controls ' + "\b\f\n\r\t" + " and emoji 😀",
            "created_at": "2026-12-10T00:00:00Z",
            "entry_id": "streaming-canonical-entry",
            "entry_type": "message",
            "nested": [True, False, None, -0.0, 1.25, {"z": "last", "a": "first"}],
            "unicode": "café",
            "int_subclass": MisleadingInt(17),
            "str_subclass": MisleadingString("canonical"),
        }
    ]
    expected = canonical_json_bytes(value)
    assert b"".join(store_module._iter_canonical_json_bytes(value)) == expected



def test_v3_streaming_encoder_does_not_rehash_string_subclass_mapping_keys() -> None:
    from sfra_memory import store as store_module

    class ChangingHashString(str):
        def __new__(cls, value: str):
            instance = super().__new__(cls, value)
            instance.hash_calls = 0
            return instance

        def __hash__(self) -> int:
            self.hash_calls += 1
            return hash(str.__str__(self)) + self.hash_calls

    key = ChangingHashString("untrusted")
    value = {key: "safe"}
    assert key.hash_calls == 1

    encoded = b"".join(store_module._iter_canonical_json_bytes(value))

    assert encoded == b'{"untrusted":"safe"}'
    assert key.hash_calls == 1


def test_v3_streaming_encoder_rejects_duplicate_canonical_string_subclass_keys() -> None:
    from sfra_memory import store as store_module
    from sfra_memory.canonical import CanonicalizationError

    class DistinctHashString(str):
        def __new__(cls, value: str, discriminator: int):
            instance = super().__new__(cls, value)
            instance.discriminator = discriminator
            return instance

        def __hash__(self) -> int:
            return hash((str.__str__(self), self.discriminator))

        def __eq__(self, other: object) -> bool:
            return self is other

    first = DistinctHashString("duplicate", 1)
    second = DistinctHashString("duplicate", 2)
    value = {first: 1, second: 2}
    assert len(value) == 2

    with pytest.raises(
        CanonicalizationError,
        match="object contains duplicate canonical string keys",
    ):
        list(store_module._iter_canonical_json_bytes(value))


def test_v3_streaming_encoder_enforces_ceiling_after_json_escape_expansion():
    from sfra_memory import store as store_module

    maximum_bytes = 5000
    # The raw code-point lower bound fits, but JSON newline escaping expands
    # each input character to two output bytes and crosses the aggregate cap.
    transcript = ["\n" * 3000]
    emitted_bytes = 0

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript exceeds the configured total size limit",
    ):
        for fragment in store_module._iter_canonical_json_bytes(
            transcript,
            maximum_bytes=maximum_bytes,
        ):
            emitted_bytes += len(fragment)

    assert 0 < emitted_bytes <= maximum_bytes


def test_v3_high_level_interaction_rejects_single_oversized_string_before_nfc_scan(monkeypatch):
    from sfra_memory import store as store_module

    monkeypatch.setattr(store_module, "_MAX_ARTIFACT_BYTES", 8192)
    monkeypatch.setattr(store_module, "_MAX_INLINE_INTERACTION_BYTES", 4096)
    monkeypatch.setattr(store_module, "_ARTIFACT_CHUNK_BYTES", 4096)

    port = _candidate_port()
    original_head = port.head
    interaction = sample_interaction(content="")
    oversized = "x" * 100_000
    interaction["entries"][0]["content"] = oversized
    normalized_values = []
    original_is_normalized = store_module.unicodedata.is_normalized

    def observe_normalization(form, value):
        if value is oversized:
            normalized_values.append(value)
        return original_is_normalized(form, value)

    monkeypatch.setattr(store_module.unicodedata, "is_normalized", observe_normalization)

    with pytest.raises(MemoryStoreError, match="interaction transcript exceeds the configured total size limit"):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id="store-v3-bounded-streaming-oversize",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert normalized_values == []
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_high_level_interaction_rejects_same_size_mutation_between_streaming_passes(monkeypatch):
    from sfra_memory import store as store_module

    port = _candidate_port()
    original_head = port.head
    interaction = sample_interaction(content="")
    entry = dict(interaction["entries"][0])
    entry["content"] = "x" * 300_000
    entries = [entry]
    interaction["entries"] = entries
    original_streamer = store_module._iter_candidate_v3_interaction_entries_json
    calls = 0

    def mutate_real_entry_between_passes(value, **kwargs):
        nonlocal calls
        if value is entries:
            calls += 1
            if calls == 2:
                # Mutate the actual builtin dict without changing encoded length
                # immediately before the second bounded stream (chunk building).
                entry["content"] = "y" * len(entry["content"])
        yield from original_streamer(value, **kwargs)

    monkeypatch.setattr(
        store_module,
        "_iter_candidate_v3_interaction_entries_json",
        mutate_real_entry_between_passes,
    )

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript changed while bounded chunks were being built",
    ):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id="store-v3-transcript-mutation-between-passes",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert calls == 2
    assert entry["content"] == "y" * 300_000
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1

def test_v3_high_level_interaction_preflights_single_field_before_nfc_scan(monkeypatch):
    from sfra_memory import store as store_module

    monkeypatch.setattr(store_module, "_MAX_ARTIFACT_BYTES", 8192)
    monkeypatch.setattr(store_module, "_MAX_INLINE_INTERACTION_BYTES", 4096)
    monkeypatch.setattr(store_module, "_ARTIFACT_CHUNK_BYTES", 4096)
    normalized_strings = []
    original_is_normalized = store_module.unicodedata.is_normalized

    def track_normalization(form, value):
        normalized_strings.append(value)
        return original_is_normalized(form, value)

    monkeypatch.setattr(store_module.unicodedata, "is_normalized", track_normalization)

    port = _candidate_port()
    original_head = port.head
    interaction = sample_interaction(content="")
    oversized = "x" * 100_000
    interaction["entries"][0]["content"] = oversized

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript exceeds the configured total size limit",
    ):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id="store-v3-bounded-streaming-oversized-single-field",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert not any(value is oversized for value in normalized_strings)
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_high_level_interaction_preflights_remaining_bytes_before_nfc_scan(monkeypatch):
    from sfra_memory import store as store_module

    monkeypatch.setattr(store_module, "_MAX_ARTIFACT_BYTES", 8192)
    monkeypatch.setattr(store_module, "_MAX_INLINE_INTERACTION_BYTES", 4096)
    monkeypatch.setattr(store_module, "_ARTIFACT_CHUNK_BYTES", 4096)
    normalized_strings = []
    original_is_normalized = store_module.unicodedata.is_normalized

    def track_normalization(form, value):
        normalized_strings.append(value)
        return original_is_normalized(form, value)

    monkeypatch.setattr(store_module.unicodedata, "is_normalized", track_normalization)

    port = _candidate_port()
    original_head = port.head
    interaction = sample_interaction(content="")
    first = "a" * 6000
    second = "b" * 6000
    interaction["entries"][0]["content"] = first
    second_entry = dict(interaction["entries"][0])
    second_entry["entry_id"] = "turn-2"
    second_entry["content"] = second
    interaction["entries"].append(second_entry)

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript exceeds the configured total size limit",
    ):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id="store-v3-bounded-streaming-combined-oversize",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert any(value is first for value in normalized_strings)
    # The first transcript entry leaves less room than the second field's
    # code-point lower bound. Reject it before the full C-level NFC scan.
    assert not any(value is second for value in normalized_strings)
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param(
            {
                "entry_type": "message",
                "created_at": "2026-12-10T00:00:00Z",
                "content": "required entry_id is absent",
            },
            id="missing-required-entry-id",
        ),
        pytest.param(
            {
                "entry_id": "invalid-enum",
                "entry_type": "not-an-entry-type",
                "created_at": "2026-12-10T00:00:00Z",
                "content": "invalid entry type",
            },
            id="unsupported-entry-type",
        ),
        pytest.param(
            {
                "entry_id": "extra-property",
                "entry_type": "message",
                "created_at": "2026-12-10T00:00:00Z",
                "content": "extra property is forbidden",
                "unrecognized_field": True,
            },
            id="additional-property",
        ),
    ],
)
def test_v3_store_rejects_chunked_interaction_entries_that_violate_exact_schema_before_commit(entry):
    record, additional = _chunked_interaction_from_entries([entry])
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="chunked interaction transcript entry does not satisfy the exact-commit interaction schema",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "store-v3-schema-reject-" + content_digest(canonical_json_bytes(entry)).split(":", 1)[1][:12],
                record,
                additional,
            )
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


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






def test_v3_store_bounds_caller_record_mapping_before_copying(monkeypatch):
    from collections.abc import Mapping
    import sfra_memory.event_ledger_v3_store as writer_module

    monkeypatch.setattr(writer_module, "_MAX_V3_INPUT_MAPPING_ITEMS", 3)

    class OversizedRecord(Mapping):
        def __init__(self):
            self.iterated = 0

        def __iter__(self):
            for index in range(60_000):
                self.iterated += 1
                yield f"field-{index}"

        def __getitem__(self, key):
            return 0

        def __len__(self):
            # A caller-controlled Mapping may under-report its size.
            return 1

    record = OversizedRecord()
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the configured object member-count limit",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id="store-v3-bounds-caller-record-mapping",
            actor_type="user",
            actor_id="synthetic-test",
            created_at="2026-12-11T12:00:00Z",
            target_type="interaction",
        )

    assert record.iterated == 4
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1




def test_v3_store_bypasses_dict_subclass_methods_for_inputs():
    class UntrustedDict(dict):
        def __iter__(self):
            raise AssertionError("caller-controlled __iter__ must not run")

        def __getitem__(self, key):
            raise AssertionError("caller-controlled __getitem__ must not run")

        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def items(self):
            raise AssertionError("caller-controlled items() must not run")

        def get(self, key, default=None):
            raise AssertionError("caller-controlled get() must not run")

    record, chunks = _chunked_interaction()
    untrusted_record = UntrustedDict(record)
    untrusted_chunks = UntrustedDict(chunks)
    port = _candidate_port()

    result = MemoryStore(port).append_record_v3(
        **_append_args(
            "store-v3-dict-subclass-inputs",
            untrusted_record,
            untrusted_chunks,
        )
    )

    assert result.commit_sha == port.head
    assert result.sequence == 1
    assert port.commits == 1



def test_v3_store_bounds_caller_payload_mapping_before_copying(monkeypatch):
    from collections.abc import Mapping
    import sfra_memory.event_ledger_v3_store as writer_module
    from sfra_memory.canonical import content_digest
    from sfra_memory.payload_chunks import SHA256_PREFIX_2_V1, payload_chunk_path

    # Let the outer record envelope (eight fields) pass, then exercise the
    # same shared hard limit on the caller-controlled additional-object map.
    limit = 16
    monkeypatch.setattr(writer_module, "_MAX_V3_INPUT_MAPPING_ITEMS", limit)

    payload = b"synthetic artifact payload"
    payload_digest = content_digest(payload)
    payload_path = payload_chunk_path(
        "artifacts",
        payload_digest,
        SHA256_PREFIX_2_V1,
    )
    manifest = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=payload_digest,
        byte_size=len(payload),
        parts=[
            PayloadChunkManifestPart(
                path=payload_path,
                sha256=payload_digest,
                byte_size=len(payload),
                path_scheme=SHA256_PREFIX_2_V1,
            )
        ],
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

    class OversizedMapping(Mapping):
        def __init__(self):
            self.iterated_paths = []
            self.read_paths = []
            self.chunks = {}

        def __iter__(self):
            for index in range(100):
                chunk = f"synthetic-payload-chunk-{index}".encode("ascii")
                path = payload_chunk_path(
                    "artifacts", content_digest(chunk), SHA256_PREFIX_2_V1
                )
                self.iterated_paths.append(path)
                self.chunks[path] = chunk
                yield path

        def __getitem__(self, key):
            self.read_paths.append(key)
            return self.chunks[key]

        def __len__(self):
            # Deliberately lie so a len()-only preflight cannot avoid testing
            # the bounded iterator traversal.
            return 1

    additional = OversizedMapping()
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="additional payload object set exceeds its hard item limit",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="computation_artifact",
            event_id="store-v3-bounds-additional-object-mapping",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="artifact",
            additional_objects=additional,
        )

    assert len(additional.iterated_paths) == limit + 1
    assert additional.read_paths == additional.iterated_paths[:limit]
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1




def test_v3_store_bounds_event_record_before_canonical_materialization(monkeypatch) -> None:
    import sfra_memory.event_ledger_v3_store as v3_store_module

    monkeypatch.setattr(v3_store_module, "MAX_BLOB_BYTES", 2048)
    port = _candidate_port()
    store = MemoryStore(port)
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="event record exceeds the configured object size limit",
    ):
        store.append_record_v3(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="v3-oversized-event-record",
            actor_type="user",
            actor_id="synthetic-" + ("x" * 4096),
            created_at="2026-12-09T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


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


def test_v3_store_rejects_bytes_subclass_in_additional_payload_mapping() -> None:
    payload = b"synthetic artifact payload"
    payload_digest = content_digest(payload)
    payload_path = payload_chunk_path(
        "artifacts",
        payload_digest,
        SHA256_PREFIX_2_V1,
    )
    manifest = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=payload_digest,
        byte_size=len(payload),
        parts=[
            PayloadChunkManifestPart(
                path=payload_path,
                sha256=payload_digest,
                byte_size=len(payload),
                path_scheme=SHA256_PREFIX_2_V1,
            )
        ],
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

    class UntrustedBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not be invoked")

        def __bool__(self):
            raise AssertionError("caller-controlled __bool__ must not be invoked")

    port = _candidate_port()
    original_head = port.head
    with pytest.raises(
        MemoryStoreError,
        match="additional payload chunks must map canonical paths to non-empty bytes",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="computation_artifact",
            event_id="store-v3-reject-bytes-subclass-extra",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="artifact",
            additional_objects={payload_path: UntrustedBytes(payload)},
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1




def test_v3_payload_mapping_rejects_duplicate_builtin_path_values_from_str_subclasses() -> None:
    payload = b"synthetic artifact payload"
    payload_digest = content_digest(payload)
    payload_path = payload_chunk_path(
        "artifacts",
        payload_digest,
        SHA256_PREFIX_2_V1,
    )
    manifest = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=payload_digest,
        byte_size=len(payload),
        parts=[
            PayloadChunkManifestPart(
                path=payload_path,
                sha256=payload_digest,
                byte_size=len(payload),
                path_scheme=SHA256_PREFIX_2_V1,
            )
        ],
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

    class UntrustedPath(str):
        def __hash__(self):
            return id(self)

        def __eq__(self, other):
            return self is other

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not be invoked")

    first_path = UntrustedPath(payload_path)
    second_path = UntrustedPath(payload_path)
    additional = {
        first_path: payload,
        second_path: payload,
    }
    assert len(additional) == 2

    port = _candidate_port()
    original_head = port.head
    with pytest.raises(
        MemoryStoreError,
        match="additional payload object mapping contains a duplicate path",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="computation_artifact",
            event_id="store-v3-duplicate-canonical-extra-path",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="artifact",
            additional_objects=additional,
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1



def test_v3_high_level_record_rejects_duplicate_canonical_str_subclass_keys() -> None:
    class UntrustedKey(str):
        def __hash__(self):
            return id(self)

        def __eq__(self, other):
            return self is other

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not be invoked")

    record = sample_interaction(content="synthetic")
    record[UntrustedKey("format")] = "untrusted duplicate"
    assert len(record) == len(sample_interaction(content="synthetic")) + 1

    port = _candidate_port()
    original_head = port.head
    with pytest.raises(
        MemoryStoreError,
        match="record mapping has a non-string or duplicate top-level key",
    ):
        MemoryStore(port).append_interaction_record_v3(
            record,
            event_id="store-v3-duplicate-canonical-record-key-high-level",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_direct_record_looks_up_custom_values_with_builtin_keys() -> None:
    from collections.abc import Mapping

    class HostileKey(str):
        def __hash__(self):
            raise AssertionError("caller-defined key hash must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined key equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined key inequality must not run")

    base_record = sample_interaction(content="synthetic V3 direct mapping lookup")

    class HostileRecord(Mapping):
        def __iter__(self):
            for key in base_record:
                yield HostileKey(key)

        def __len__(self) -> int:
            return len(base_record)

        def __getitem__(self, key):
            assert type(key) is str, "V3 record lookup must receive a builtin key"
            return base_record[key]

    port = _candidate_port()
    result = MemoryStore(port).append_record_v3(
        HostileRecord(),
        record_kind="interaction_record",
        event_id="store-v3-canonical-record-key-lookup",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=base_record["created_at"],
        target_type="interaction",
    )

    assert result.commit_sha == port.head
    stored = json.loads(port.snapshots[result.commit_sha][result.object_path])
    assert stored["format"] == "sfra.interaction-record.v1"


def test_v3_high_level_interaction_looks_up_custom_values_with_builtin_keys() -> None:
    from collections.abc import Mapping

    class HostileKey(str):
        def __hash__(self):
            raise AssertionError("caller-defined key hash must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined key equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined key inequality must not run")

    base_record = sample_interaction(content="synthetic V3 high-level mapping lookup")

    class HostileRecord(Mapping):
        def __iter__(self):
            for key in base_record:
                yield HostileKey(key)

        def __len__(self) -> int:
            return len(base_record)

        def __getitem__(self, key):
            assert type(key) is str, "V3 high-level lookup must receive a builtin key"
            return base_record[key]

    port = _candidate_port()
    result = MemoryStore(port).append_interaction_record_v3(
        HostileRecord(),
        event_id="store-v3-high-level-canonical-key-lookup",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=base_record["created_at"],
    )

    assert result.commit_sha == port.head
    stored = json.loads(port.snapshots[result.commit_sha][result.object_path])
    assert stored["format"] == "sfra.interaction-record.v1"


def test_v3_payload_preparation_looks_up_custom_chunks_with_builtin_paths() -> None:
    from collections.abc import Mapping
    from sfra_memory.reader import MemoryReader

    record, additional = _chunked_interaction()
    original_paths = tuple(additional)
    assert original_paths

    class HostilePath(str):
        def __hash__(self):
            raise AssertionError("caller-defined path hash must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined path equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined path inequality must not run")

    class HostilePathMapping(Mapping):
        def __iter__(self):
            for path in original_paths:
                yield HostilePath(path)

        def __len__(self) -> int:
            return len(original_paths)

        def __getitem__(self, key):
            assert type(key) is str, "payload lookup must receive a builtin canonical path"
            return additional[key]

    port = _candidate_port()
    result = MemoryStore(port).append_record_v3(
        **_append_args(
            "store-v3-canonical-additional-path-lookup",
            record,
            HostilePathMapping(),
        )
    )

    assert result.commit_sha == port.head
    stored = json.loads(port.snapshots[result.commit_sha][result.object_path])
    restored = MemoryReader(port).load_interaction_transcript(
        result.object_sha256,
        commit_sha=result.commit_sha,
    )
    reconstructed = b"".join(
        port.snapshots[result.commit_sha][part["path"]]
        for part in stored["transcript_payload"]["parts"]
    )
    assert restored == json.loads(reconstructed)


def test_v3_direct_record_rejects_duplicate_canonical_str_subclass_keys() -> None:
    class UntrustedKey(str):
        def __hash__(self):
            return id(self)

        def __eq__(self, other):
            return self is other

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not be invoked")

    record = sample_interaction(content="synthetic")
    record[UntrustedKey("format")] = "untrusted duplicate"

    port = _candidate_port()
    original_head = port.head
    with pytest.raises(
        MemoryStoreError,
        match="record mapping has a non-string or duplicate top-level key",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id="store-v3-duplicate-canonical-record-key-direct",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1

def test_v3_high_level_artifact_rejects_bytes_subclass_before_size_check() -> None:
    class UntrustedBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not be invoked")

        def __bool__(self):
            raise AssertionError("caller-controlled __bool__ must not be invoked")

    port = _candidate_port()
    original_head = port.head
    with pytest.raises(
        ValueError,
        match="artifact payload must be non-empty bytes",
    ):
        MemoryStore(port).append_artifact_payload_v3(
            {},
            UntrustedBytes(b"synthetic payload"),
            event_id="store-v3-reject-bytes-subclass-high-level",
            actor_type="system",
            actor_id="synthetic-test",
            created_at="2026-12-11T12:00:00Z",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1



def test_github_gitdata_commit_files_rejects_bytes_subclass_before_blob_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class UntrustedBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not be invoked")

        def __bool__(self):
            raise AssertionError("caller-controlled __bool__ must not be invoked")

    port = object.__new__(GitHubGitDataPort)
    monkeypatch.setattr(port, "branch_head", lambda _branch: HEAD_1)
    monkeypatch.setattr(port, "_validate_memory_path", lambda _path: None)
    monkeypatch.setattr(
        port,
        "_commit_tree_sha",
        lambda _commit: pytest.fail("untrusted bytes subclass reached blob/tree creation"),
    )

    with pytest.raises(ValueError, match="Git blobs must be non-empty bytes"):
        port.commit_files(
            {"memory/v1/objects/sha256/test.bin": UntrustedBytes(b"synthetic payload")},
            expected_head=HEAD_1,
            message="reject custom bytes at adapter boundary",
            branch=BRANCH,
        )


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

def test_v3_store_decodes_a_large_transcript_entry_once_across_4k_chunks(
    monkeypatch,
) -> None:
    from sfra_memory import event_ledger_v3_store as writer_module

    port = _candidate_port()
    record = sample_interaction(content="")
    entry = dict(record["entries"][0])
    entry["entry_type"] = "decision"
    # Every 4 KiB segment carries a distinct prefix so the fixture creates
    # unique content-addressed chunks rather than relying on deduplication.
    entry["content"] = "".join(
        f"{index:08x}" + ("x" * (4096 - 8))
        for index in range(256)
    )
    transcript_bytes = canonical_json_bytes([entry])
    chunk_size = 4 * 1024
    chunks = tuple(
        transcript_bytes[offset : offset + chunk_size]
        for offset in range(0, len(transcript_bytes), chunk_size)
    )
    parts = []
    additional = {}
    chunk_digests = []
    for chunk in chunks:
        digest = content_digest(chunk)
        chunk_digests.append(digest)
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

    assert len(transcript_bytes) > 1024 * 1024
    assert len(chunks) >= 256
    assert len(set(chunk_digests)) == len(chunks)

    record["entries"] = []
    record["transcript_payload"] = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type="application/vnd.sfra.interaction-entries+json",
        sha256=content_digest(transcript_bytes),
        byte_size=len(transcript_bytes),
        parts=parts,
        expected_media_type="application/vnd.sfra.interaction-entries+json",
    )

    original_raw_decode = writer_module.json.JSONDecoder.raw_decode
    large_entry_decode_lengths = []

    def track_large_entry_decodes(decoder, value, idx=0):
        if len(value) > 512 * 1024:
            large_entry_decode_lengths.append(len(value))
        return original_raw_decode(decoder, value, idx)

    monkeypatch.setattr(
        writer_module.json.JSONDecoder,
        "raw_decode",
        track_large_entry_decodes,
    )
    appended = MemoryStore(port).append_record_v3(
        **_append_args(
            "store-v3-decode-large-transcript-entry-once",
            record,
            additional,
        )
    )

    # The scanner must frame the entry incrementally and call the JSON
    # decoder once, after the closing brace arrives. Re-decoding the growing
    # prefix for each chunk makes this count grow with the number of chunks.
    assert large_entry_decode_lengths == [len(transcript_bytes) - 2]
    event = json.loads(
        port.read_file(appended.commit_sha, event_record_path(appended.event_sha256))
    )
    assert event["event_type"] == "decision_recorded"
    assert port.head == appended.commit_sha


@pytest.mark.parametrize(
    "transcript_bytes",
    [
        pytest.param(b"[1]", id="non-object-entry"),
        pytest.param(b'[{"z":1,"a":2}]', id="non-canonical-entry"),
        pytest.param(
            b'[{"content":"x","created_at":"2026-12-10T00:00:00Z","entry_id":"e","entry_type":"decision"},]',
            id="trailing-comma",
        ),
        pytest.param(
            b'[{"content":"x","created_at":"2026-12-10T00:00:00Z","entry_id":"e","entry_type":"decision"}]trailing',
            id="trailing-data",
        ),
        pytest.param(b'[{"entry_type":"decision"', id="incomplete-array"),
        pytest.param(b'[{"entry_type":"decision","content":"\xf0\x9f"}]', id="incomplete-utf8"),
        pytest.param(
            b'[{"entry_type":"message","value":' + b"9" * 5000 + b'}]',
            id="integer-conversion-limit",
        ),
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


def test_v3_store_accepts_utf8_codepoint_split_across_payload_chunks() -> None:
    from sfra_memory.reader import MemoryReader

    record = sample_interaction(content="")
    entries = [dict(record["entries"][0])]
    entries[0]["entry_type"] = "decision"
    entries[0]["content"] = 'prefix-😀-escaped "quote", backslash \\ and braces } ] [ -suffix'
    transcript_bytes = canonical_json_bytes(entries)
    emoji_bytes = "😀".encode("utf-8")
    emoji_start = transcript_bytes.index(emoji_bytes)
    # End the first immutable payload chunk in the middle of the four-byte
    # UTF-8 code point. The incremental decoder must carry its prefix forward.
    split_at = emoji_start + 2
    chunks = (transcript_bytes[:split_at], transcript_bytes[split_at:])
    assert chunks[0].endswith(emoji_bytes[:2])
    assert chunks[1].startswith(emoji_bytes[2:])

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
    appended = MemoryStore(port).append_record_v3(
        **_append_args(
            "store-v3-valid-utf8-split-across-chunks",
            record,
            additional,
        )
    )

    event = json.loads(port.read_file(appended.commit_sha, event_record_path(appended.event_sha256)))
    assert event["event_type"] == "decision_recorded"
    restored = MemoryReader(port).load_interaction_transcript(
        appended.object_sha256,
        commit_sha=appended.commit_sha,
    )
    assert restored == entries
    assert port.commits == 1
    assert len(port.snapshots) == 2


def test_v3_store_rejects_deeply_nested_chunked_transcript_before_commit() -> None:
    record = sample_interaction(content="")
    nesting_depth = 10_000
    nested_value = b'{"value":' * nesting_depth + b"0" + b"}" * nesting_depth
    transcript_bytes = (
        b'[{"entry_type":"message","nested":' + nested_value + b"}]"
    )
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
                "store-v3-deeply-nested-stream",
                record,
                additional,
            )
        )

    # RecursionError from the JSON decoder is normalized and fails before the
    # first immutable write, just like other malformed transcript streams.
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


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

    from jsonschema import Draft202012Validator
    from sfra_memory.event_ledger_v3_store import _prepare_payload

    # This unit isolates immutable flat-path reuse. Schema semantics are
    # exercised by append_record_v3 integration tests; pass an explicit
    # validator because chunked transcript preparation now requires one.
    record_schema_validator = Draft202012Validator({
        "type": "object",
        "properties": {"entries": {"type": "array", "items": {"type": "object"}}},
    })
    prepared = _prepare_payload(
        SimpleNamespace(port=ExactReadPort()),
        HEAD_1,
        IndexedWriter(),
        "interaction_record",
        record,
        None,
        record_schema_validator=record_schema_validator,
    )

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

    if failure_point == "tail_event_sha256":
        monkeypatch.setattr(
            EventLedgerV3IndexWriter,
            failure_point,
            property(lambda _writer: fail()),
        )
    else:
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


def test_v3_high_level_interaction_stops_at_byte_limit_before_later_invalid_entry(monkeypatch):
    monkeypatch.setattr("sfra_memory.store._MAX_ARTIFACT_BYTES", 256)
    port = _candidate_port()
    before = port.head
    interaction = sample_interaction(content="")
    interaction["entries"][0]["content"] = "x" * 512
    interaction["entries"].append("later invalid entry")

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript exceeds the configured total size limit",
    ):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id="store-v3-stop-at-transcript-byte-limit",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert port.head == before
    assert port.commits == 0
    assert len(port.snapshots) == 1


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



def test_v3_high_level_interaction_rejects_deeply_nested_entries_before_commit() -> None:
    port = _candidate_port()
    original_head = port.head
    interaction = sample_interaction(content="")
    nested_value: dict[str, object] = {"leaf": "synthetic"}
    for _ in range(10_000):
        nested_value = {"value": nested_value}
    interaction["entries"] = [{
        "entry_type": "message",
        "nested": nested_value,
    }]

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript cannot be canonically serialized within the configured bounds",
    ):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id="store-v3-high-level-deep-nesting-before-commit",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize(
    "entry_value",
    [
        pytest.param(float("nan"), id="non-finite-number"),
        pytest.param(object(), id="unsupported-python-object"),
    ],
)
def test_v3_high_level_interaction_normalizes_canonicalization_value_errors_before_commit(
    entry_value: object,
) -> None:
    port = _candidate_port()
    original_head = port.head
    interaction = sample_interaction(content="")
    interaction["entries"] = [{
        "entry_type": "message",
        "value": entry_value,
    }]

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript cannot be canonically serialized within the configured bounds",
    ):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id="store-v3-high-level-canonicalization-value-error-before-commit",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert port.head == original_head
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
    review_args = _v3_assignment_args(
        review,
        "store-v3-facet-review",
        actor_type="user",
        actor_id="owner",
    )
    reviewed = store.append_record_v3(**review_args)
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

    before_review_replay_commits = port.commits
    before_review_replay_snapshots = len(port.snapshots)
    review_replay = store.append_record_v3(**review_args)
    assert review_replay.idempotent_replay is True
    assert review_replay.commit_sha == reviewed.commit_sha
    assert review_replay.sequence == reviewed.sequence
    assert port.commits == before_review_replay_commits
    assert len(port.snapshots) == before_review_replay_snapshots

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

    # A legitimate taxonomy proposal must replay both the original proposal
    # and its rejected review successor without rejecting valid lineage.
    taxonomy_proposal = json.loads(
        port.read_file(reviewed.commit_sha, "memory/v1/taxonomy/core-v1.json")
    )
    taxonomy_proposal.update({
        "version": 2,
        "status": "review",
        "created_at": "2026-12-09T10:16:00Z",
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": taxonomy_sha,
        },
        "description": "Synthetic taxonomy proposal over a valid reviewed assignment history.",
        "review": None,
    })
    taxonomy_result = store.propose_taxonomy_v3(
        taxonomy_proposal,
        event_id="store-v3-taxonomy-after-assignment-review",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at="2026-12-09T10:16:00Z",
    )
    assert taxonomy_result.sequence == 4
    assert taxonomy_result.idempotent_replay is False

    audited_after_taxonomy = audit_event_ledger_stream(
        port,
        taxonomy_result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited_after_taxonomy.complete is True
    assert audited_after_taxonomy.event_count == 4
    assert audited_after_taxonomy.facet_assignment_events_verified == 2
    assert audited_after_taxonomy.facet_assignment_reviews_verified == 1
    assert audited_after_taxonomy.facet_assignment_cardinality_groups_verified == 1
    assert audited_after_taxonomy.orphan_facet_assignment_reference_count == 0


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


@pytest.mark.parametrize(
    ("metadata", "event_type", "target_type"),
    [
        ({"record_kind": "facet_assignment"}, "ordinary_event", "artifact"),
        ({}, "facet_assignment_proposed", "artifact"),
        ({}, "ordinary_event", "facet_assignment"),
    ],
)
def test_v3_legacy_history_detector_recognizes_each_assignment_marker(
    metadata, event_type, target_type
) -> None:
    from sfra_memory.event_ledger import build_event_ledger_indexes

    store = MemoryStore(_candidate_port())
    event = {
        "actor": {"actor_id": "legacy-user", "actor_type": "user"},
        "created_at": "2026-12-12T12:00:00Z",
        "event_id": "legacy-marker-detection",
        "event_type": event_type,
        "format": "sfra.memory.event.v1",
        "metadata": metadata,
        "payload_sha256": "sha256:" + ("a" * 64),
        "previous_event_sha256": None,
        "schema_version": 1,
        "sequence": 1,
        "target": {"target_type": target_type, "target_id": "synthetic-target"},
    }
    raw = canonical_json_bytes(event)
    digest = content_digest(raw)
    store._read_exact_candidate_file = lambda _head, _path: raw
    event_pair, _root = build_event_ledger_indexes(
        [(event["event_id"], digest)],
        leaf_capacity=8,
        fanout=4,
    )

    assert store._candidate_event_history_has_facet_assignments(
        "a" * 40,
        event_pair,
    ) is True


@pytest.mark.parametrize("metadata", [None, [], "not-an-object"])
def test_v3_legacy_history_detector_rejects_malformed_event_metadata(metadata) -> None:
    from sfra_memory.event_ledger import build_event_ledger_indexes

    store = MemoryStore(_candidate_port())
    event = {
        "actor": {"actor_id": "legacy-user", "actor_type": "user"},
        "created_at": "2026-12-12T12:00:00Z",
        "event_id": "legacy-malformed-metadata",
        "event_type": "interaction_record_added",
        "format": "sfra.memory.event.v1",
        "metadata": metadata,
        "payload_sha256": "sha256:" + ("a" * 64),
        "previous_event_sha256": None,
        "schema_version": 1,
        "sequence": 1,
        "target": {"target_type": "artifact", "target_id": "synthetic-target"},
    }
    raw = canonical_json_bytes(event)
    digest = content_digest(raw)
    store._read_exact_candidate_file = lambda _head, _path: raw
    event_pair, _root = build_event_ledger_indexes(
        [(event["event_id"], digest)],
        leaf_capacity=8,
        fanout=4,
    )

    with pytest.raises(
        MemoryStoreError,
        match="candidate historical event record 1 is invalid",
    ):
        store._candidate_event_history_has_facet_assignments(
            "a" * 40,
            event_pair,
        )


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
    artifact_created_at = "2026-12-12T12:05:00+03:00"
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
        created_at="2026-12-12T12:06:00+03:00",
    )
    assignment["target"].update({
        "target_id": appended_artifact.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": source_commit,
    })
    # Preserve the non-UTC RFC3339 spelling in the immutable V3 object while
    # the Reader evaluates the half-open interval using normalized UTC instants.
    assignment.update({
        "valid_from": "2026-12-12T12:06:00+03:00",
        "valid_until": "2026-12-12T12:08:00+03:00",
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")

    invalid_assignment = dict(assignment)
    invalid_assignment["valid_from"] = "2026-12-12T12:09:00+03:00"
    invalid_assignment["valid_until"] = "2026-12-12T12:08:00+03:00"
    invalid_assignment["assignment_id"] = logical_record_id(
        invalid_assignment,
        "assignment_id",
    )
    before_invalid_head = port.head
    before_invalid_commits = port.commits
    before_invalid_snapshots = len(port.snapshots)
    with pytest.raises(
        MemorySchemaError,
        match="assignment valid_from must be earlier than valid_until",
    ):
        store.append_record_v3(
            **_v3_assignment_args(
                invalid_assignment,
                "store-v3-reader-facet-query-invalid-window",
            )
        )
    assert port.head == before_invalid_head
    assert port.commits == before_invalid_commits
    assert len(port.snapshots) == before_invalid_snapshots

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
        as_of="2026-12-12T09:06:00Z",
    )
    assert result["memory_commit_sha"] == appended_assignment.commit_sha
    assert result["as_of"] == "2026-12-12T09:06:00Z"
    assert result["family_match_counts"] == {"artifacts": 1}
    assert result["total_matches"] == 1
    assert result["candidate_window_full"] is False
    assert len(result["results"]) == 1
    selected = result["results"][0]
    assert selected["family"] == "artifacts"
    assert selected["object_sha256"] == appended_artifact.object_sha256
    assert selected["record"]["artifact_id"] == appended_artifact.logical_id
    assert selected["facet_assignments"] == [assignment]
    assert selected["facet_assignments"][0]["valid_from"] == "2026-12-12T12:06:00+03:00"
    assert selected["facet_assignments"][0]["valid_until"] == "2026-12-12T12:08:00+03:00"
    assert reader.load_artifact_payload(
        appended_artifact.object_sha256,
        commit_sha=appended_assignment.commit_sha,
    ) == artifact_payload

    # Start is inclusive: the exact valid_from instant above matched. A query
    # one microsecond before it and one exactly at valid_until must not match.
    before_window = reader.query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_assignment.commit_sha,
        as_of="2026-12-12T09:05:59.999999Z",
    )
    assert before_window["as_of"] == "2026-12-12T09:05:59.999999Z"
    assert before_window["results"] == []

    at_exclusive_end = reader.query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_assignment.commit_sha,
        as_of="2026-12-12T12:08:00+03:00",
    )
    assert at_exclusive_end["as_of"] == "2026-12-12T09:08:00Z"
    assert at_exclusive_end["results"] == []

    review_time = "2026-12-12T12:07:00+03:00"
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
        as_of="2026-12-12T09:07:30Z",
    )
    assert reviewed_result["memory_commit_sha"] == appended_review.commit_sha
    assert reviewed_result["as_of"] == "2026-12-12T09:07:30Z"
    assert reviewed_result["family_match_counts"] == {"artifacts": 1}
    assert reviewed_result["total_matches"] == 1
    assert len(reviewed_result["results"]) == 1
    reviewed_selected = reviewed_result["results"][0]
    assert reviewed_selected["object_sha256"] == appended_artifact.object_sha256
    # The public Reader projects the authenticated terminal representative;
    # immutable predecessors remain in the EventLedger and Auditor history.
    assert reviewed_selected["facet_assignments"] == [reviewed_assignment]
    assert reviewed_selected["facet_assignments"][0]["valid_from"] == "2026-12-12T12:06:00+03:00"
    assert reviewed_selected["facet_assignments"][0]["valid_until"] == "2026-12-12T12:08:00+03:00"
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
        as_of="2026-12-12T09:07:30Z",
    )
    assert confirmed_result["memory_commit_sha"] == appended_review.commit_sha
    assert confirmed_result["as_of"] == "2026-12-12T09:07:30Z"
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
        "content_hash": appended_relation.object_sha256,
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


def test_v3_store_rejects_reopen_proposal_with_changed_active_cardinality_value_before_commit() -> None:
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
        "value": "artifact.kind.two",
    })
    proposed_with_predecessor["assignment_id"] = logical_record_id(
        proposed_with_predecessor,
        "assignment_id",
    )

    with pytest.raises(
        MemorySchemaError,
        match="successor proposal cannot change an active cardinality-one value during an overlapping validity window",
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
        "origin": "reviewer",
        "created_at": "2026-12-09T10:17:00Z",
        "supersedes": proposal["assignment_id"],
        "review": {
            "reviewer": "owner",
            "reviewed_at": "2026-12-09T10:17:00Z",
            "outcome": "rejected",
        },
    })
    superseded["assignment_id"] = logical_record_id(superseded, "assignment_id")

    with pytest.raises(
        MemorySchemaError,
        match="facet supersession must be an authenticated owner decision",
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


@pytest.mark.parametrize(
    ("target_type", "body"),
    [
        (
            "entity",
            {"entity": {"entity_id": "ent:" + "a" * 64}},
        ),
        (
            "relation",
            {"relation": {"relation_id": "rel:" + "b" * 64}},
        ),
    ],
)
def test_reader_rejects_typed_registry_targets_on_generic_knowledge_records(
    target_type: str,
    body: dict[str, object],
) -> None:
    from sfra_memory.reader import MemoryReader

    assignment = {
        "target": {
            "target_type": target_type,
            "target_id": next(iter(body.values()))[
                "entity_id" if target_type == "entity" else "relation_id"
            ],
        }
    }
    # A generic record must not impersonate a typed Registry identity just
    # because its body happens to carry a similarly named nested field.
    generic_record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "knowledge_note",
        "record_id": "sha256:" + "c" * 64,
        "body": body,
    }
    assert MemoryReader._assignment_targets_record(assignment, generic_record) is False


def test_reader_matches_entity_and_relation_targets_only_to_their_record_kinds() -> None:
    from sfra_memory.reader import MemoryReader

    entity_id = "ent:" + "a" * 64
    relation_id = "rel:" + "b" * 64
    entity_assignment = {"target": {"target_type": "entity", "target_id": entity_id}}
    relation_assignment = {"target": {"target_type": "relation", "target_id": relation_id}}
    entity_record = {
        "record_kind": "entity",
        "body": {"entity": {"entity_id": entity_id}},
    }
    relation_record = {
        "record_kind": "relation",
        "body": {"relation": {"relation_id": relation_id}},
    }

    assert MemoryReader._assignment_targets_record(entity_assignment, entity_record) is True
    assert MemoryReader._assignment_targets_record(relation_assignment, relation_record) is True


def test_v3_assignment_idempotent_replay_revalidates_current_entity_registry() -> None:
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
        "fixture/v3-assignment-replay-target",
        "Synthetic assignment replay target",
    )
    unrelated_entity = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/v3-assignment-replay-unrelated",
        "Synthetic unrelated registry member",
    )

    def append_entity(record, event_id):
        return store.append_record_v3(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-assignment-replay-test",
            created_at=record["created_at"],
            target_type="entity",
        )

    target_result = append_entity(entity, "v3-assignment-replay-target")
    unrelated_result = append_entity(unrelated_entity, "v3-assignment-replay-unrelated")

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-09T10:20:00Z",
    )
    assignment["target"].update({
        "target_type": "entity",
        "target_id": entity["body"]["entity"]["entity_id"],
        "content_hash": target_result.object_sha256,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    assignment_args = _v3_assignment_args(
        assignment,
        "v3-assignment-replay-target-event",
    )
    appended = store.append_record_v3(**assignment_args)
    assert appended.sequence == 3

    # Corrupt an unrelated Registry member in an immutable descendant while
    # keeping the assignment EventRecord, assignment object, lineage roots and
    # EventLedger roots untouched. Exact idempotent replay must still validate
    # the complete current Entity Registry and reject this damaged snapshot.
    corrupted_member = canonical_json_bytes({
        "format": "sfra.knowledge-record.v1",
        "record_kind": "entity",
        "record_id": unrelated_result.logical_id,
        "body": {"entity": {
            "entity_id": unrelated_entity["body"]["entity"]["entity_id"],
        }},
    })
    corrupted_commit = port.commit_files(
        {unrelated_result.object_path: corrupted_member},
        expected_head=appended.commit_sha,
        message="synthetic descendant with corrupt unrelated Entity Registry member",
        branch=BRANCH,
    )
    assert port.read_file(corrupted_commit, appended.object_path) == canonical_json_bytes(assignment)
    assert port.read_file(
        corrupted_commit,
        event_record_path(appended.event_sha256),
    ) == port.read_file(
        appended.commit_sha,
        event_record_path(appended.event_sha256),
    )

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
    assert target_result.sequence == 1
    assert unrelated_result.sequence == 2


@pytest.mark.parametrize(
    ("event_override", "indexed_event_id", "expected_error", "expected_assignment"),
    [
        pytest.param({}, None, None, False, id="ordinary-event"),
        pytest.param(
            {"metadata": []},
            None,
            "strict v1 event envelope",
            False,
            id="metadata-not-object",
        ),
        pytest.param(
            {"sequence": 2},
            None,
            "ordered index position",
            False,
            id="event-sequence-mismatch",
        ),
        pytest.param(
            {"previous_event_sha256": "sha256:" + ("b" * 64)},
            None,
            "previous-event hash chain",
            False,
            id="broken-previous-event-link",
        ),
        pytest.param(
            {},
            "different-indexed-event-id",
            "event-ID index",
            False,
            id="event-id-root-mismatch",
        ),
        pytest.param(
            {
                "event_type": "facet_assignment_proposed",
                "metadata": {"record_kind": "interaction_record"},
            },
            None,
            None,
            True,
            id="assignment-event-type-with-mismatched-metadata",
        ),
        pytest.param(
            {
                "event_type": "interaction_record_added",
                "metadata": {"record_kind": "facet_assignment"},
            },
            None,
            None,
            True,
            id="assignment-record-kind-with-mismatched-event-type",
        ),
        pytest.param(
            {
                "event_type": "interaction_record_added",
                "metadata": {"record_kind": "interaction_record"},
                "target": {"target_id": "legacy-assignment", "target_type": "facet_assignment"},
            },
            None,
            None,
            True,
            id="assignment-target-type-with-mismatched-event-markers",
        ),
    ],
)
def test_v3_lineage_bootstrap_validates_historical_event_envelopes_indexes_and_chain(
    event_override: dict[str, object],
    indexed_event_id: str | None,
    expected_error: str | None,
    expected_assignment: bool,
) -> None:
    from test_store import BRANCH
    from sfra_memory.event_ledger import EventLedgerIndexError, build_event_ledger_indexes

    port = _candidate_port()
    event = {
        "actor": {"actor_id": "legacy-user", "actor_type": "user"},
        "created_at": "2026-12-12T12:00:00Z",
        "event_id": "legacy-bootstrap-event-check",
        "event_type": "interaction_record_added",
        "format": "sfra.memory.event.v1",
        "metadata": {"record_kind": "interaction_record"},
        "payload_sha256": "sha256:" + ("a" * 64),
        "previous_event_sha256": None,
        "schema_version": 1,
        "sequence": 1,
        "target": {"target_id": "legacy-interaction", "target_type": "interaction"},
    }
    event.update(event_override)
    event_bytes = canonical_json_bytes(event)
    event_digest = content_digest(event_bytes)
    event_path = event_record_path(event_digest)
    original_head = port.head
    legacy_head = port.commit_files(
        {event_path: event_bytes},
        expected_head=original_head,
        message="synthetic legacy EventRecord for lineage bootstrap validation",
        branch=BRANCH,
    )

    # Build structurally valid ordered/digest roots. The mismatch case stores a
    # different ID in the ID root while retaining the EventRecord on an
    # immutable descendant, so verify_event() must reject the missing mapping.
    indexed_id = indexed_event_id or event["event_id"]
    event_pair, _root = build_event_ledger_indexes(
        [(indexed_id, event_digest)],
        leaf_capacity=8,
        fanout=4,
    )

    store = MemoryStore(port)
    if expected_error is not None:
        with pytest.raises(MemoryStoreError, match=expected_error):
            store._candidate_event_history_has_facet_assignments(
                legacy_head,
                event_pair,
            )
    else:
        assert store._candidate_event_history_has_facet_assignments(
            legacy_head,
            event_pair,
        ) is expected_assignment

    # The read-only bootstrap preflight must not write or reinterpret the
    # already-issued immutable descendant.
    assert port.head == legacy_head
    assert port.commits == 1
    assert len(port.snapshots) == 2
    assert port.read_file(legacy_head, event_path) == event_bytes


def test_v3_lineage_bootstrap_carries_hash_chain_across_pages_and_finds_late_assignment_marker(
    monkeypatch,
) -> None:
    from test_store import BRANCH
    from sfra_memory.event_ledger import (
        EVENT_RECORD_PATH_PREFIX,
        EventLedgerIndexPair,
        build_event_ledger_indexes,
    )

    port = _candidate_port()
    updates: dict[str, bytes] = {}
    event_entries: list[tuple[str, str]] = []
    previous_event_sha256: str | None = None

    for sequence in range(1, 130):
        event_id = f"legacy-bootstrap-page-boundary-{sequence:03d}"
        event = {
            "actor": {"actor_id": "legacy-user", "actor_type": "user"},
            "created_at": "2026-12-12T12:00:00Z",
            "event_id": event_id,
            "event_type": "interaction_record_added",
            "format": "sfra.memory.event.v1",
            "metadata": {"record_kind": "interaction_record"},
            "payload_sha256": "sha256:" + ("a" * 64),
            "previous_event_sha256": previous_event_sha256,
            "schema_version": 1,
            "sequence": sequence,
            "target": {
                "target_id": f"legacy-target-{sequence:03d}",
                # The only assignment marker is deliberately in page two.
                "target_type": "facet_assignment" if sequence == 129 else "interaction",
            },
        }
        raw_event = canonical_json_bytes(event)
        event_sha256 = content_digest(raw_event)
        updates[event_record_path(event_sha256)] = raw_event
        event_entries.append((event_id, event_sha256))
        previous_event_sha256 = event_sha256

    draft_pair, _root = build_event_ledger_indexes(
        event_entries,
        leaf_capacity=8,
        fanout=4,
    )
    root_bytes = draft_pair.root_descriptor()
    committed_updates = dict(updates)
    committed_updates.update(draft_pair.pending_updates())

    original_head = port.head
    legacy_head = port.commit_files(
        committed_updates,
        expected_head=original_head,
        message="synthetic 129-event legacy history and persisted EventLedger indexes",
        branch=BRANCH,
    )
    event_pair = EventLedgerIndexPair.from_root_descriptor(
        port,
        legacy_head,
        root_bytes,
    )

    page_calls: list[tuple[int, int]] = []
    original_page = event_pair.page

    def track_page(start: int, limit: int):
        page_calls.append((start, limit))
        return original_page(start, limit)

    monkeypatch.setattr(event_pair, "page", track_page)

    exact_reads: list[tuple[str, str]] = []
    original_streaming_read = port.read_file_streaming

    def track_exact_read(commit_sha: str, object_path: str):
        exact_reads.append((commit_sha, object_path))
        return original_streaming_read(commit_sha, object_path)

    # MemoryStore deliberately prefers the streaming reader, so instrument
    # the actual exact-read path rather than the unused compatibility fallback.
    monkeypatch.setattr(port, "read_file_streaming", track_exact_read)

    store = MemoryStore(port)
    assert store._candidate_event_history_has_facet_assignments(
        legacy_head,
        event_pair,
    ) is True

    assert page_calls == [(0, 128), (128, 128)]
    event_record_reads = [
        (commit_sha, object_path)
        for commit_sha, object_path in exact_reads
        if object_path.startswith(EVENT_RECORD_PATH_PREFIX)
    ]
    assert len(event_record_reads) == 129
    assert all(commit_sha == legacy_head for commit_sha, _ in event_record_reads)
    assert len({object_path for _, object_path in event_record_reads}) == 129
    assert port.head == legacy_head
    assert port.commits == 1
    assert len(port.snapshots) == 2


def test_v3_lineage_bootstrap_rejects_histories_over_work_limit_before_event_reads(
    monkeypatch,
) -> None:
    from test_store import BRANCH
    from sfra_memory.audit_contract import MAX_AUDIT_ITEMS_PER_INVOCATION

    port = _candidate_port()
    store = MemoryStore(port)
    reads: list[tuple[str, str]] = []

    def unexpected_event_read(commit_sha: str, path: str):
        reads.append((commit_sha, path))
        pytest.fail("over-limit lineage bootstrap must reject before any EventRecord read")

    monkeypatch.setattr(store, "_read_exact_candidate_file", unexpected_event_read)

    class _OverLimitPair:
        event_count = MAX_AUDIT_ITEMS_PER_INVOCATION + 1

        @staticmethod
        def page(_start: int, _limit: int):
            pytest.fail("over-limit lineage bootstrap must reject before page traversal")

    with pytest.raises(
        MemoryStoreError,
        match=f"{MAX_AUDIT_ITEMS_PER_INVOCATION:,}-item EventRecord work limit",
    ):
        store._candidate_event_history_has_facet_assignments(port.head, _OverLimitPair())

    assert reads == []
    assert port.head == "0" * 40
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize(
    ("missing_index", "expected_error"),
    [
        pytest.param("ordered", "historical EventLedger page 0 is invalid", id="ordered-page-node"),
        pytest.param("event-id", "does not match all EventLedger indexes", id="event-id-mapping-node"),
        pytest.param("event-digest", "does not match all EventLedger indexes", id="event-digest-mapping-node"),
    ],
)
def test_v3_lineage_bootstrap_normalizes_corrupt_index_nodes_to_memory_store_error(
    missing_index: str,
    expected_error: str,
) -> None:
    from sfra_memory.event_ledger import (
        EventLedgerIndexPair,
        build_event_ledger_indexes,
        event_id_key,
        event_ledger_node_path,
    )

    port = _candidate_port()
    # Make the first ordered event also the minimum Event-ID key so that the
    # event-id variant deterministically traverses the first mapping child.
    event_ids = sorted(
        (f"legacy-index-node-{sequence:03d}" for sequence in range(1, 130)),
        key=event_id_key,
    )
    updates: dict[str, bytes] = {}
    entries: list[tuple[str, str]] = []
    previous_event_sha256: str | None = None

    for sequence, event_id in enumerate(event_ids, start=1):
        event = {
            "actor": {"actor_id": "legacy-user", "actor_type": "user"},
            "created_at": "2026-12-12T12:00:00Z",
            "event_id": event_id,
            "event_type": "interaction_record_added",
            "format": "sfra.memory.event.v1",
            "metadata": {"record_kind": "interaction_record"},
            "payload_sha256": "sha256:" + ("a" * 64),
            "previous_event_sha256": previous_event_sha256,
            "schema_version": 1,
            "sequence": sequence,
            "target": {
                "target_id": f"legacy-target-{sequence:03d}",
                "target_type": "interaction",
            },
        }
        raw_event = canonical_json_bytes(event)
        event_sha256 = content_digest(raw_event)
        updates[event_record_path(event_sha256)] = raw_event
        entries.append((event_id, event_sha256))
        previous_event_sha256 = event_sha256

    pair, _root = build_event_ledger_indexes(
        entries,
        leaf_capacity=8,
        fanout=4,
    )
    root_bytes = pair.root_descriptor()
    updates.update(pair.pending_updates())
    initial_head = port.head
    legacy_head = port.commit_files(
        updates,
        expected_head=initial_head,
        message="synthetic legacy EventLedger for malformed-index bootstrap regression",
        branch=BRANCH,
    )

    root = json.loads(root_bytes)
    index_root_field = {
        "ordered": "ordered_root",
        "event-id": "event_id_index_root",
        "event-digest": "event_digest_root",
    }[missing_index]
    index_root = root[index_root_field]
    root_path = event_ledger_node_path(index_root["sha256"])
    root_bytes_for_index = port.read_file(legacy_head, root_path)
    assert isinstance(root_bytes_for_index, bytes)
    root_node = json.loads(root_bytes_for_index)
    assert root_node["leaf"] is False
    if missing_index == "event-digest":
        first_event_digest = entries[0][1]
        child = next(
            descriptor
            for descriptor in root_node["children"]
            if descriptor["min"] <= first_event_digest <= descriptor["max"]
        )
    else:
        child = root_node["children"][0]
    missing_child_path = event_ledger_node_path(child["sha256"])

    descendant = port.commit_files(
        {},
        expected_head=legacy_head,
        message=f"synthetic descendant missing {missing_index} EventLedger child",
        branch=BRANCH,
        remove_paths=(missing_child_path,),
    )
    event_pair = EventLedgerIndexPair.from_root_descriptor(port, descendant, root_bytes)

    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(MemoryStoreError, match=expected_error):
        MemoryStore(port)._candidate_event_history_has_facet_assignments(
            descendant,
            event_pair,
        )

    assert port.head == before_head == descendant
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots
    assert port.read_file(legacy_head, missing_child_path) is not None
    assert port.read_file(descendant, missing_child_path) is None


def test_v3_store_normalizes_chunked_entry_canonicalization_recursion_before_commit(monkeypatch) -> None:
    from sfra_memory import event_ledger_v3_store as v3_store_module

    record, additional = _chunked_interaction()
    port = _candidate_port()
    original_head = port.head
    original_canonical = v3_store_module.canonical_json_bytes

    def fail_canonicalize_message(value):
        if isinstance(value, dict) and value.get("entry_type") == "message":
            raise RecursionError("synthetic canonical serialization depth overflow")
        return original_canonical(value)

    # JSON decoding of the entry succeeds. Force only the subsequent canonical
    # serialization step to overflow so this covers the second recursion site
    # independently from the existing 10,000-level raw_decode regression.
    monkeypatch.setattr(
        v3_store_module,
        "canonical_json_bytes",
        fail_canonicalize_message,
    )

    with pytest.raises(
        MemoryStoreError,
        match="chunked interaction transcript is not canonical JSON entries",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "store-v3-canonicalization-recursion",
                record,
                additional,
            )
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize("state", ["superseded", "proposed"])
def test_v3_store_rejects_unsupported_assignment_predecessor_edges_before_commit(
    state: str,
) -> None:
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    proposal = _v3_assignment_with_taxonomy(taxonomy_sha)
    proposed = store.append_record_v3(
        **_v3_assignment_args(proposal, "store-v3-unsupported-predecessor-proposal")
    )
    before_head = port.head
    before_commits = port.commits
    before_snapshot_count = len(port.snapshots)
    before_snapshot = dict(port.snapshots[before_head])
    sidecar = json.loads(before_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    lineage_root_bytes = before_snapshot[sidecar["lineage_root_path"]]
    lineage = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        before_head,
        lineage_root_bytes,
    )
    assert lineage.assignment_event_count == 1
    assert lineage.get_reviewed_successor_reference(proposal["assignment_id"]) is None

    invalid = dict(proposal)
    invalid["state"] = state
    invalid["supersedes"] = proposal["assignment_id"]
    if state == "proposed":
        # A same-value proposal successor is valid; a different value cannot
        # bypass the active cardinality-one predecessor.
        invalid["value"] = "artifact.kind.two"
    invalid["assignment_id"] = logical_record_id(invalid, "assignment_id")
    with pytest.raises(MemorySchemaError, match="candidate facet assignment failed"):
        store.append_record_v3(
            **_v3_assignment_args(
                invalid,
                f"store-v3-unsupported-predecessor-{state}",
                actor_type="assistant",
                actor_id="model",
            )
        )

    assert port.head == before_head == proposed.commit_sha
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshot_count
    assert port.snapshots[before_head] == before_snapshot
    after_lineage = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        before_head,
        lineage_root_bytes,
    )
    assert after_lineage.assignment_event_count == 1
    assert after_lineage.get_reviewed_successor_reference(proposal["assignment_id"]) is None


@pytest.mark.parametrize(
    "stale_field",
    [
        "event_count",
        "assignment_event_count",
        "event_ledger_root_sha256",
        "lineage_root_content",
    ],
)
def test_v3_store_rejects_lineage_sidecar_not_anchored_to_exact_event_ledger_head(
    stale_field: str,
) -> None:
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal = _v3_assignment_with_taxonomy(taxonomy_sha)
    proposed = store.append_record_v3(
        **_v3_assignment_args(proposal, f"store-v3-stale-lineage-anchor-{stale_field}-proposal")
    )
    prior_sidecar = port.read_file(
        proposed.commit_sha,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    )
    assert prior_sidecar is not None

    interaction = store.append_record_v3(
        **_append_args(
            f"store-v3-stale-lineage-anchor-{stale_field}-interaction",
            sample_interaction("advance EventLedger while retaining assignment lineage"),
        )
    )
    current_sidecar = port.read_file(
        interaction.commit_sha,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    )
    current_event_head = port.read_file(interaction.commit_sha, EVENT_LEDGER_HEAD_PATH)
    assert current_sidecar is not None
    assert current_event_head is not None
    current_sidecar_object = json.loads(current_sidecar)
    current_event_head_object = json.loads(current_event_head)
    assert current_sidecar_object["event_count"] == 2
    assert current_sidecar_object["event_ledger_root_sha256"] == current_event_head_object["root_sha256"]

    # Build a new immutable descendant whose sidecar is individually valid
    # JSON but is no longer anchored to the descendant's exact EventLedger.
    stale_sidecar = dict(current_sidecar_object)
    if stale_field == "event_count":
        stale_sidecar["event_count"] = 1
    elif stale_field == "assignment_event_count":
        assert stale_sidecar["assignment_event_count"] == 1
        # This remains schema-valid and within the EventLedger count (2), but
        # disagrees with the immutable lineage B+ root's actual count (1).
        stale_sidecar["assignment_event_count"] = 2
    elif stale_field == "event_ledger_root_sha256":
        expected_root = stale_sidecar["event_ledger_root_sha256"]
        stale_sidecar["event_ledger_root_sha256"] = (
            "sha256:" + ("0" * 64 if expected_root != "sha256:" + ("0" * 64) else "1" * 64)
        )
    stale_sidecar_bytes = canonical_json_bytes(stale_sidecar)
    descendant_updates = {FACET_ASSIGNMENT_LINEAGE_HEAD_PATH: stale_sidecar_bytes}
    if stale_field == "lineage_root_content":
        # Keep the sidecar itself unchanged and replace only the immutable root
        # blob at its canonical path, proving the SHA-256 content binding.
        lineage_root_path = current_sidecar_object["lineage_root_path"]
        original_root_bytes = port.read_file(interaction.commit_sha, lineage_root_path)
        assert isinstance(original_root_bytes, bytes)
        stale_sidecar_bytes = current_sidecar
        descendant_updates = {lineage_root_path: original_root_bytes + b" "}
    stale_descendant = port.commit_files(
        descendant_updates,
        expected_head=interaction.commit_sha,
        message=f"synthetic descendant with stale lineage {stale_field}",
    )
    assert stale_descendant != interaction.commit_sha
    assert port.read_file(interaction.commit_sha, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH) == current_sidecar
    assert port.read_file(stale_descendant, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH) == stale_sidecar_bytes
    if stale_field == "lineage_root_content":
        assert port.read_file(interaction.commit_sha, lineage_root_path) == original_root_bytes
        assert port.read_file(stale_descendant, lineage_root_path) == original_root_bytes + b" "

    # The independent public read-only Auditor must enforce the same exact
    # EventLedger anchor, not merely the append path.
    from sfra_memory.event_ledger import (
        EventLedgerStreamAuditError,
        audit_event_ledger_stream,
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="lineage HEAD/root validation failed",
    ):
        audit_event_ledger_stream(
            port,
            stale_descendant,
            page_size=1,
        )

    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(MemoryStoreError, match="lineage sidecar failed exact-head validation"):
        MemoryStore(port).append_record_v3(
            **_append_args(
                f"store-v3-stale-lineage-anchor-{stale_field}-must-not-commit",
                sample_interaction("reject stale assignment lineage anchor before writing"),
            )
        )
    assert port.head == stale_descendant
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots




def test_v3_writer_concurrent_same_idempotency_key_becomes_exact_replay() -> None:
    event_id = "store-v3-concurrent-same-event"
    record = sample_interaction("identical competing v3 interaction payload")

    class ConcurrentSameV3EventPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                self.competing_result = MemoryStore(self).append_record_v3(
                    **_append_args(event_id, record)
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = _candidate_port(ConcurrentSameV3EventPort())
    replay = MemoryStore(port).append_record_v3(**_append_args(event_id, record))

    assert port.competing_result is not None
    assert port.competing_result.idempotent_replay is False
    assert port.competing_result.sequence == 1
    assert replay.idempotent_replay is True
    assert replay.sequence == port.competing_result.sequence
    assert replay.commit_sha == port.competing_result.commit_sha == port.head
    assert replay.event_sha256 == port.competing_result.event_sha256
    assert replay.object_sha256 == port.competing_result.object_sha256
    assert port.commit_attempts == 2  # winner and stale attempt; replay commits nothing
    assert port.commits == 1
    assert len(port.snapshots) == 2
    assert port.force_used is False

    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        replay.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 1
    assert audited.event_record_file_count == 1
    assert audited.orphan_event_record_count == 0
    assert audited.catalogue_object_files_verified == 1
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }




def test_v3_writer_exhausts_retry_budget_without_partial_loser_commit() -> None:
    class ContinuouslyCompetingV3AppendPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.races_remaining = 2
            self.in_competitor_commit = False
            self.competitor_results = []
            self.original_commit_attempts = 0
            self.competitor_commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            if self.in_competitor_commit:
                self.competitor_commit_attempts += 1
                return super().commit_files(
                    updates,
                    expected_head=expected_head,
                    message=message,
                    branch=branch,
                )

            self.original_commit_attempts += 1
            if self.races_remaining:
                winner_number = len(self.competitor_results) + 1
                self.races_remaining -= 1
                self.in_competitor_commit = True
                try:
                    winner = MemoryStore(self).append_record_v3(
                        **_append_args(
                            f"store-v3-retry-exhaustion-winner-{winner_number}",
                            sample_interaction(
                                f"concurrent v3 writer {winner_number} wins this retry"
                            ),
                        )
                    )
                    self.competitor_results.append(winner)
                finally:
                    self.in_competitor_commit = False

            # Each competitor has advanced the real branch HEAD. The original
            # v3 writer now reaches the normal exact-head guard with a stale SHA.
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = _candidate_port(ContinuouslyCompetingV3AppendPort())
    losing_event_id = "store-v3-retry-exhaustion-loser"

    with pytest.raises(
        BranchConflict,
        match="memory branch changed during each bounded candidate v3 write attempt",
    ):
        MemoryStore(port, max_retries=2).append_record_v3(
            **_append_args(
                losing_event_id,
                sample_interaction("v3 writer must not partially persist this record"),
            )
        )

    assert [result.sequence for result in port.competitor_results] == [1, 2]
    assert [result.event_id for result in port.competitor_results] == [
        "store-v3-retry-exhaustion-winner-1",
        "store-v3-retry-exhaustion-winner-2",
    ]
    assert port.competitor_results[0].commit_sha != port.competitor_results[1].commit_sha
    assert port.competitor_results[-1].commit_sha == port.head
    assert port.original_commit_attempts == 2
    assert port.competitor_commit_attempts == 2
    assert port.races_remaining == 0
    assert port.commits == 2
    assert len(port.snapshots) == 3
    assert port.force_used is False

    snapshot = port.snapshots[port.head]
    head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    assert head["event_count"] == 2
    assert head["sequence"] == 2
    assert head["event_sha256"] == port.competitor_results[-1].event_sha256
    assert head["previous_event_sha256"] == port.competitor_results[0].event_sha256

    persisted_events = [
        json.loads(snapshot[event_record_path(result.event_sha256)])
        for result in port.competitor_results
    ]
    assert [event["event_id"] for event in persisted_events] == [
        result.event_id for result in port.competitor_results
    ]
    assert [event["sequence"] for event in persisted_events] == [1, 2]
    assert persisted_events[1]["previous_event_sha256"] == content_digest(
        canonical_json_bytes(persisted_events[0])
    )
    assert losing_event_id not in {event["event_id"] for event in persisted_events}

    persisted_catalogue = json.loads(snapshot["memory/v1/catalogue/current.json"])
    assert persisted_catalogue["generation"] == 2
    assert persisted_catalogue["event_head"]["sequence"] == 2
    assert persisted_catalogue["event_head"]["event_id"] == persisted_events[1]["event_id"]

    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.commit_sha == port.head
    assert audited.event_count == audited.verified_event_count == 2
    assert audited.event_record_file_count == 2
    assert audited.orphan_event_record_count == 0
    assert audited.orphan_payload_chunk_file_count is None
    assert audited.catalogue_object_files_verified == 2
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 2,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v3_writer_retries_after_a_competing_v3_append_wins_fast_forward_race() -> None:
    class CompetingV3AppendPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                # A second v3 Store commits a real interaction while the
                # original writer is inside its expected-head commit attempt.
                self.competing_result = MemoryStore(self).append_record_v3(
                    **_append_args(
                        "store-v3-concurrent-winner",
                        sample_interaction("competing v3 writer committed first"),
                    )
                )
            # The original caller now reaches the ordinary exact-head guard
            # with its stale expected_head and receives BranchConflict.
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = _candidate_port(CompetingV3AppendPort())
    original = MemoryStore(port).append_record_v3(
        **_append_args(
            "store-v3-original-writer-retries",
            sample_interaction("original v3 writer retries on the new head"),
        )
    )

    assert port.competing_result is not None
    assert port.competing_result.sequence == 1
    assert original.sequence == 2
    assert original.commit_sha == port.head
    assert original.commit_sha != port.competing_result.commit_sha
    assert port.commit_attempts == 3  # winner, stale attempt, successful retry
    assert port.commits == 2
    assert len(port.snapshots) == 3
    assert port.force_used is False

    final_snapshot = port.snapshots[original.commit_sha]
    final_head = json.loads(final_snapshot[EVENT_LEDGER_HEAD_PATH])
    assert final_head["event_count"] == 2
    assert final_head["sequence"] == 2
    assert final_head["previous_event_sha256"] == port.competing_result.event_sha256
    assert json.loads(
        final_snapshot[event_record_path(original.event_sha256)]
    )["previous_event_sha256"] == port.competing_result.event_sha256

    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        original.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.commit_sha == original.commit_sha
    assert audited.event_count == audited.verified_event_count == 2
    assert audited.event_record_file_count == 2
    assert audited.orphan_event_record_count == 0
    assert audited.catalogue_object_files_verified == 2
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 2,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v3_writer_rejects_competing_reuse_of_event_id_with_different_payload() -> None:
    from sfra_memory.store import IdempotencyConflict

    class CompetingSameEventIdPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                self.competing_result = MemoryStore(self).append_record_v3(
                    **_append_args(
                        "store-v3-concurrent-same-event-id",
                        sample_interaction("competing writer owns this event ID"),
                    )
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = _candidate_port(CompetingSameEventIdPort())
    with pytest.raises(IdempotencyConflict):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "store-v3-concurrent-same-event-id",
                sample_interaction("stale writer attempted different content"),
            )
        )

    assert port.competing_result is not None
    assert port.competing_result.sequence == 1
    assert port.head == port.competing_result.commit_sha
    assert port.commit_attempts == 2  # winner commit and stale original attempt
    assert port.commits == 1
    assert len(port.snapshots) == 2
    assert port.force_used is False

    snapshot = port.snapshots[port.head]
    head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    assert head["event_count"] == 1
    assert head["event_id_key"] == event_id_key("store-v3-concurrent-same-event-id")

    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 1
    assert audited.event_record_file_count == 1
    assert audited.orphan_event_record_count == 0
    assert audited.catalogue_object_files_verified == 1
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v3_writer_concurrent_chunked_same_idempotency_key_becomes_exact_replay() -> None:
    from sfra_memory.reader import MemoryReader

    event_id = "store-v3-concurrent-chunked-same-event"
    record, chunks = _chunked_interaction(
        content="identical chunked v3 replay payload " + ("R" * 1_500),
    )
    manifest_parts = record["transcript_payload"]["parts"]
    expected_entries = json.loads(
        b"".join(chunks[part["path"]] for part in manifest_parts).decode("utf-8")
    )

    class ConcurrentSameChunkedV3EventPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                self.competing_result = MemoryStore(self).append_record_v3(
                    **_append_args(event_id, record, chunks)
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = _candidate_port(ConcurrentSameChunkedV3EventPort())
    replay = MemoryStore(port).append_record_v3(
        **_append_args(event_id, record, chunks)
    )

    assert port.competing_result is not None
    assert port.competing_result.idempotent_replay is False
    assert port.competing_result.sequence == 1
    assert replay.idempotent_replay is True
    assert replay.sequence == port.competing_result.sequence
    assert replay.commit_sha == port.competing_result.commit_sha == port.head
    assert replay.event_sha256 == port.competing_result.event_sha256
    assert replay.object_sha256 == port.competing_result.object_sha256
    assert port.commit_attempts == 2  # winner and stale attempt; replay commits nothing
    assert port.commits == 1
    assert len(port.snapshots) == 2
    assert port.force_used is False

    snapshot = port.snapshots[replay.commit_sha]
    assert all(part["path"] in snapshot for part in manifest_parts)
    restored = MemoryReader(port).load_interaction_transcript(
        replay.object_sha256,
        commit_sha=replay.commit_sha,
    )
    assert restored == expected_entries

    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        replay.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.commit_sha == replay.commit_sha
    assert audited.event_count == audited.verified_event_count == 1
    assert audited.event_record_file_count == 1
    assert audited.orphan_event_record_count == 0
    assert audited.payload_chunks_verified == len(manifest_parts)
    assert audited.payload_chunk_file_count == len(chunks)
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.audit_report is not None
    payload_counters = audited.audit_report["phase_counters"]["orphan_payload_chunks"]
    assert payload_counters["location_reference_count"] == len(chunks)
    assert payload_counters["location_descriptor_file_count"] == len(chunks)
    assert payload_counters["payload_chunk_file_count"] == len(chunks)
    assert audited.catalogue_object_files_verified == 1
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v3_writer_rejects_concurrent_chunked_same_idempotency_key_with_different_payload() -> None:
    from sfra_memory.reader import MemoryReader
    from sfra_memory.store import IdempotencyConflict

    event_id = "store-v3-concurrent-chunked-conflicting-event"
    winning_record, winning_chunks = _chunked_interaction(
        content="winning chunked v3 payload " + ("W" * 1_700),
    )
    losing_record, losing_chunks = _chunked_interaction(
        content="losing chunked v3 payload " + ("L" * 2_100),
    )
    winning_parts = winning_record["transcript_payload"]["parts"]
    losing_parts = losing_record["transcript_payload"]["parts"]
    expected_entries = json.loads(
        b"".join(winning_chunks[part["path"]] for part in winning_parts).decode("utf-8")
    )
    losing_only_paths = set(losing_chunks) - set(winning_chunks)
    assert losing_only_paths

    class ConcurrentConflictingChunkedV3EventPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                self.competing_result = MemoryStore(self).append_record_v3(
                    **_append_args(event_id, winning_record, winning_chunks)
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = _candidate_port(ConcurrentConflictingChunkedV3EventPort())
    with pytest.raises(IdempotencyConflict):
        MemoryStore(port).append_record_v3(
            **_append_args(event_id, losing_record, losing_chunks)
        )

    assert port.competing_result is not None
    assert port.competing_result.idempotent_replay is False
    assert port.competing_result.sequence == 1
    assert port.head == port.competing_result.commit_sha
    assert port.commit_attempts == 2  # winner commit and stale original attempt
    assert port.commits == 1
    assert len(port.snapshots) == 2
    assert port.force_used is False

    snapshot = port.snapshots[port.head]
    assert all(part["path"] in snapshot for part in winning_parts)
    assert all(path not in snapshot for path in losing_only_paths)
    restored = MemoryReader(port).load_interaction_transcript(
        port.competing_result.object_sha256,
        commit_sha=port.head,
    )
    assert restored == expected_entries

    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.commit_sha == port.head
    assert audited.event_count == audited.verified_event_count == 1
    assert audited.event_record_file_count == 1
    assert audited.orphan_event_record_count == 0
    assert audited.payload_chunks_verified == len(winning_parts)
    assert audited.payload_chunk_file_count == len(winning_chunks)
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.audit_report is not None
    payload_counters = audited.audit_report["phase_counters"]["orphan_payload_chunks"]
    assert payload_counters["location_reference_count"] == len(winning_chunks)
    assert payload_counters["location_descriptor_file_count"] == len(winning_chunks)
    assert payload_counters["payload_chunk_file_count"] == len(winning_chunks)
    assert audited.catalogue_object_files_verified == 1
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v3_high_level_interaction_writer_fast_forward_retry_preserves_chunked_payload_maps() -> None:
    from sfra_memory.reader import MemoryReader

    class CompetingChunkedV3AppendPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                winning_record = sample_interaction(
                    content=("shared transcript prefix " + ("x" * 400_000) + ("w" * 600_000))
                )
                self.winning_entries = winning_record["entries"]
                self.competing_result = MemoryStore(self).append_interaction_record_v3(
                    winning_record,
                    event_id="store-v3-high-level-chunked-concurrent-winner",
                    actor_type="user",
                    actor_id="synthetic-test",
                    created_at=winning_record["created_at"],
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = _candidate_port(CompetingChunkedV3AppendPort())
    losing_record = sample_interaction(
        content=("shared transcript prefix " + ("x" * 400_000) + ("l" * 600_000))
    )
    losing_entries = losing_record["entries"]
    original = MemoryStore(port).append_interaction_record_v3(
        losing_record,
        event_id="store-v3-high-level-chunked-original-retries",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=losing_record["created_at"],
    )

    assert port.competing_result is not None
    assert port.competing_result.sequence == 1
    assert original.sequence == 2
    assert port.commit_attempts == 3  # winner, stale attempt, successful retry
    assert port.commits == 2
    assert len(port.snapshots) == 3
    assert original.commit_sha == port.head
    assert original.commit_sha != port.competing_result.commit_sha
    assert port.force_used is False

    # Both high-level manifests survive reload/replan. The shared 400 KiB
    # prefix produces one common immutable chunk across the two transcripts.
    snapshot = port.snapshots[original.commit_sha]
    winner_object = json.loads(port.read_file(original.commit_sha, port.competing_result.object_path))
    original_object = json.loads(port.read_file(original.commit_sha, original.object_path))
    winner_parts = winner_object["transcript_payload"]["parts"]
    original_parts = original_object["transcript_payload"]["parts"]
    winner_paths = {part["path"] for part in winner_parts}
    original_paths = {part["path"] for part in original_parts}
    assert len(winner_parts) == len(original_parts) == 3
    assert len(winner_paths & original_paths) == 1

    reader = MemoryReader(port)
    restored_winner = reader.load_interaction_transcript(
        port.competing_result.object_sha256,
        commit_sha=original.commit_sha,
    )
    restored_original = reader.load_interaction_transcript(
        original.object_sha256,
        commit_sha=original.commit_sha,
    )
    assert restored_winner == port.winning_entries
    assert restored_original == losing_entries

    head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    assert head["event_count"] == 2
    assert head["previous_event_sha256"] == port.competing_result.event_sha256
    winner_event = json.loads(snapshot[event_record_path(port.competing_result.event_sha256)])
    original_event = json.loads(snapshot[event_record_path(original.event_sha256)])
    assert winner_event["sequence"] == 1
    assert original_event["sequence"] == 2
    assert original_event["previous_event_sha256"] == port.competing_result.event_sha256

    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        original.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    expected_payload_paths = winner_paths | original_paths
    expected_manifest_part_count = len(winner_parts) + len(original_parts)
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 2
    assert audited.event_record_file_count == 2
    assert audited.orphan_event_record_count == 0
    assert audited.payload_chunks_verified == expected_manifest_part_count == 6
    assert audited.payload_chunk_file_count == len(expected_payload_paths) == 5
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.audit_report is not None
    payload_counters = audited.audit_report["phase_counters"]["orphan_payload_chunks"]
    assert payload_counters["location_reference_count"] == len(expected_payload_paths)
    assert payload_counters["location_descriptor_file_count"] == len(expected_payload_paths)
    assert payload_counters["payload_chunk_file_count"] == len(expected_payload_paths)
    assert audited.catalogue_object_files_verified == 2
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 2,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v3_high_level_artifact_writer_fast_forward_retry_preserves_payload_maps() -> None:
    from sfra_memory.reader import MemoryReader

    created_at = "2026-12-12T12:00:00Z"

    def artifact_record(source_commit: str) -> dict:
        return {
            "format": "sfra.computation-artifact.v1",
            "schema_version": 1,
            "artifact_kind": "b1_context_pack",
            "created_at": created_at,
            "source_binding": {
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "commit_sha": source_commit,
                "scope": "ГП/",
            },
            "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
            "payload": {"media_type": "application/octet-stream"},
        }

    winning_record = artifact_record("b" * 40)
    winning_payload = b"W" * 1_000_000
    original_record = artifact_record("a" * 40)
    original_payload = b"L" * 1_000_000

    class CompetingHighLevelArtifactPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                self.competing_result = MemoryStore(self).append_artifact_payload_v3(
                    winning_record,
                    winning_payload,
                    event_id="store-v3-high-level-artifact-concurrent-winner",
                    actor_type="system",
                    actor_id="synthetic-test",
                    created_at=created_at,
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = _candidate_port(CompetingHighLevelArtifactPort())
    original = MemoryStore(port).append_artifact_payload_v3(
        original_record,
        original_payload,
        event_id="store-v3-high-level-artifact-original-retries",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=created_at,
    )

    assert port.competing_result is not None
    assert port.competing_result.sequence == 1
    assert original.sequence == 2
    assert port.commit_attempts == 3  # winner, stale original attempt, retry
    assert port.commits == 2
    assert len(port.snapshots) == 3
    assert original.commit_sha == port.head
    assert original.commit_sha != port.competing_result.commit_sha
    assert port.force_used is False

    snapshot = port.snapshots[original.commit_sha]
    winner_object = json.loads(snapshot[port.competing_result.object_path])
    original_object = json.loads(snapshot[original.object_path])
    winner_parts = winner_object["payload"]["parts"]
    original_parts = original_object["payload"]["parts"]
    winner_paths = {part["path"] for part in winner_parts}
    original_paths = {part["path"] for part in original_parts}
    assert len(winner_parts) == len(original_parts) == 3
    assert winner_paths.isdisjoint(original_paths)
    assert all(path in snapshot for path in winner_paths | original_paths)

    reader = MemoryReader(port)
    assert reader.load_artifact_payload(
        port.competing_result.object_sha256,
        commit_sha=original.commit_sha,
    ) == winning_payload
    assert reader.load_artifact_payload(
        original.object_sha256,
        commit_sha=original.commit_sha,
    ) == original_payload

    event_head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    assert event_head["event_count"] == 2
    assert event_head["sequence"] == 2
    assert event_head["previous_event_sha256"] == port.competing_result.event_sha256
    winner_event = json.loads(snapshot[event_record_path(port.competing_result.event_sha256)])
    original_event = json.loads(snapshot[event_record_path(original.event_sha256)])
    assert winner_event["sequence"] == 1
    assert original_event["sequence"] == 2
    assert original_event["previous_event_sha256"] == port.competing_result.event_sha256

    from sfra_memory.event_ledger import audit_event_ledger_stream

    audited = audit_event_ledger_stream(
        port,
        original.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    expected_payload_paths = winner_paths | original_paths
    expected_manifest_parts = len(winner_parts) + len(original_parts)
    assert audited.complete is True
    assert audited.commit_sha == original.commit_sha
    assert audited.event_count == audited.verified_event_count == 2
    assert audited.event_record_file_count == 2
    assert audited.orphan_event_record_count == 0
    assert audited.payload_chunks_verified == expected_manifest_parts == 6
    assert audited.payload_chunk_file_count == len(expected_payload_paths) == 6
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.audit_report is not None
    payload_counters = audited.audit_report["phase_counters"]["orphan_payload_chunks"]
    assert payload_counters["location_reference_count"] == len(expected_payload_paths)
    assert payload_counters["location_descriptor_file_count"] == len(expected_payload_paths)
    assert payload_counters["payload_chunk_file_count"] == len(expected_payload_paths)
    assert audited.catalogue_object_files_verified == 2
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 0,
        "facet_assignments": 0,
        "computation_artifacts": 2,
    }


def test_v3_high_level_interaction_rejects_custom_entry_iterator_before_traversal() -> None:
    class UntrustedEntries(list):
        def __iter__(self):
            raise AssertionError("caller-controlled entry iterator must not be invoked")

    record = sample_interaction()
    record["entries"] = UntrustedEntries(record["entries"])
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(ValueError, match="interaction entries must be a list"):
        MemoryStore(port).append_interaction_record_v3(
            record,
            event_id="store-v3-reject-custom-entry-iterator",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_high_level_interaction_bounds_record_mapping_before_copying(monkeypatch):
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_V3_HIGH_LEVEL_INPUT_MAPPING_ITEMS", 3)

    class OversizedRecord(Mapping):
        def __init__(self):
            self.iterated = 0

        def __iter__(self):
            for index in range(60_000):
                self.iterated += 1
                yield f"field-{index}"

        def __getitem__(self, key):
            return 0

        def __len__(self):
            return 1

    record = OversizedRecord()
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the configured object member-count limit",
    ):
        MemoryStore(port).append_interaction_record_v3(
            record,
            event_id="store-v3-high-level-interaction-mapping-bound",
            actor_type="user",
            actor_id="synthetic-test",
            created_at="2026-12-11T12:00:00Z",
        )

    assert record.iterated == 4
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1



def test_v3_high_level_artifact_bounds_record_mapping_before_copying(monkeypatch):
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_V3_HIGH_LEVEL_INPUT_MAPPING_ITEMS", 3)

    class OversizedRecord(Mapping):
        def __init__(self):
            self.iterated = 0

        def __iter__(self):
            for index in range(60_000):
                self.iterated += 1
                yield f"field-{index}"

        def __getitem__(self, key):
            return 0

        def __len__(self):
            return 1

    record = OversizedRecord()
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the configured object member-count limit",
    ):
        MemoryStore(port).append_artifact_payload_v3(
            record,
            b"synthetic artifact bytes",
            event_id="store-v3-high-level-artifact-mapping-bound",
            actor_type="system",
            actor_id="synthetic-test",
            created_at="2026-12-11T12:00:00Z",
        )

    assert record.iterated == 4
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1



def test_v3_direct_record_append_preflights_object_size_before_canonical_materialization(monkeypatch) -> None:
    import sfra_memory.event_ledger_v3_store as v3_writer
    from sfra_memory.github_gitdata import MAX_BLOB_BYTES

    port = _candidate_port()
    original_head = port.head
    record = sample_interaction(content="")
    record["oversized_extension"] = "x" * (MAX_BLOB_BYTES + 1)

    def unexpected_materialization(*_args, **_kwargs):
        pytest.fail("oversized record reached the materializing canonical serializer")

    monkeypatch.setattr(v3_writer, "canonical_json_bytes", unexpected_materialization)
    monkeypatch.setattr(v3_writer, "logical_record_id", unexpected_materialization)

    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the single-object size limit",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id="store-v3-oversized-record-preflight-before-canonical-bytes",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_direct_record_append_rejects_logical_id_overhead_at_blob_boundary() -> None:
    from sfra_memory.canonical import canonical_json_bytes
    from sfra_memory.github_gitdata import MAX_BLOB_BYTES

    port = _candidate_port()
    original_head = port.head
    record = sample_interaction(content="")
    record["oversized_extension"] = ""
    unsigned_size = len(canonical_json_bytes(record))
    assert unsigned_size < MAX_BLOB_BYTES

    # The unsigned identity payload is exactly at the Blob cap. Adding the
    # fixed logical-ID member pushes the final EventRecord over the cap.
    record["oversized_extension"] = "x" * (MAX_BLOB_BYTES - unsigned_size)
    assert len(canonical_json_bytes(record)) == MAX_BLOB_BYTES

    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the single-object size limit",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id="store-v3-record-logical-id-overhead-exceeds-blob-cap",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1



def test_v3_direct_record_append_rejects_nested_mutation_between_id_and_serialization(monkeypatch) -> None:
    from sfra_memory import store as store_module

    port = _candidate_port()
    original_head = port.head
    record = sample_interaction(content="")
    record["synthetic_extension"] = {"value": "before"}
    original_encoder = store_module._iter_canonical_json_bytes
    mutation_seen = False

    def mutate_before_serialization(value, **kwargs):
        nonlocal mutation_seen
        if (
            isinstance(value, dict)
            and "interaction_id" in value
            and value.get("synthetic_extension", {}).get("value") == "before"
            and not mutation_seen
        ):
            value["synthetic_extension"]["value"] = "after"
            mutation_seen = True
        yield from original_encoder(value, **kwargs)

    monkeypatch.setattr(
        store_module,
        "_iter_canonical_json_bytes",
        mutate_before_serialization,
    )

    with pytest.raises(
        MemoryStoreError,
        match="record changed during canonical serialization",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id="store-v3-record-mutated-between-id-and-object-serialization",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="interaction",
        )

    assert mutation_seen is True
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_direct_record_append_validates_detached_serialized_snapshot(monkeypatch) -> None:
    port = _candidate_port()
    record = sample_interaction(content="")
    record["synthetic_extension"] = {"value": "before"}
    store = MemoryStore(port)
    original_validate = store._schema_validate
    validated_values = []

    def mutate_external_record_before_validation(
        head,
        schema_name,
        validated_record,
        *,
        validate_facet_semantics=True,
    ):
        # Model the caller mutating its original nested object after immutable
        # object bytes exist but before exact-commit schema validation starts.
        record["synthetic_extension"]["value"] = "after"
        validated_values.append(
            validated_record["synthetic_extension"]["value"]
        )
        return original_validate(
            head,
            schema_name,
            validated_record,
            validate_facet_semantics=validate_facet_semantics,
        )

    monkeypatch.setattr(
        store,
        "_schema_validate",
        mutate_external_record_before_validation,
    )
    result = store.append_record_v3(
        record,
        record_kind="interaction_record",
        event_id="store-v3-detached-snapshot-before-schema-validation",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=record["created_at"],
        target_type="interaction",
    )

    stored = json.loads(port.snapshots[result.commit_sha][result.object_path])
    assert record["synthetic_extension"]["value"] == "after"
    assert validated_values == ["before"]
    assert stored["synthetic_extension"]["value"] == "before"


def test_v3_direct_record_append_bounds_mutation_before_object_materialization(monkeypatch) -> None:
    from sfra_memory import store as store_module

    port = _candidate_port()
    original_head = port.head
    record = sample_interaction(content="")
    record["synthetic_extension"] = {"value": "before"}
    original_encoder = store_module._iter_canonical_json_bytes
    mutation_seen = False

    def enlarge_before_serialization(value, **kwargs):
        nonlocal mutation_seen
        if (
            isinstance(value, dict)
            and "interaction_id" in value
            and value.get("synthetic_extension", {}).get("value") == "before"
            and not mutation_seen
        ):
            value["synthetic_extension"]["value"] = "x" * (MAX_BLOB_BYTES + 1)
            mutation_seen = True
        yield from original_encoder(value, **kwargs)

    monkeypatch.setattr(
        store_module,
        "_iter_canonical_json_bytes",
        enlarge_before_serialization,
    )

    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the single-object size limit",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id="store-v3-record-growth-before-bounded-materialization",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="interaction",
        )

    assert mutation_seen is True
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1

def test_v3_direct_record_append_bounds_custom_mapping_before_lookup(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.event_ledger_v3_store as writer_module

    monkeypatch.setattr(writer_module, "_MAX_V3_INPUT_MAPPING_ITEMS", 3)

    class OversizedRecord(Mapping):
        def __init__(self) -> None:
            self.iterated_keys: list[str] = []
            self.read_keys: list[str] = []
            self.get_called = False

        def __iter__(self):
            for index in range(100):
                key = f"field-{index}"
                self.iterated_keys.append(key)
                yield key

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key: str) -> int:
            self.read_keys.append(key)
            return len(self.read_keys)

        def get(self, key, default=None):
            self.get_called = True
            raise AssertionError("caller-controlled Mapping.get must not run before bounded copying")

    record = OversizedRecord()
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the configured object member-count limit",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id="store-v3-direct-record-custom-mapping-bound",
            actor_type="user",
            actor_id="synthetic-test",
            created_at="2026-12-13T12:00:00Z",
            target_type="interaction",
        )

    assert record.iterated_keys == ["field-0", "field-1", "field-2", "field-3"]
    assert record.read_keys == ["field-0", "field-1", "field-2"]
    assert record.get_called is False
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_payload_preparation_bounds_custom_additional_objects_mapping(
    monkeypatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.event_ledger_v3_store as writer_module
    from sfra_memory.canonical import content_digest
    from sfra_memory.payload_chunks import SHA256_PREFIX_2_V1, payload_chunk_path

    monkeypatch.setattr(writer_module, "_MAX_V3_INPUT_MAPPING_ITEMS", 3)

    class OversizedObjects(Mapping):
        def __init__(self) -> None:
            self.iterated_paths: list[str] = []
            self.read_paths: list[str] = []
            self.chunks: dict[str, bytes] = {}

        def __iter__(self):
            for index in range(100):
                chunk = f"synthetic-interaction-chunk-{index}".encode("ascii")
                path = payload_chunk_path(
                    "interactions", content_digest(chunk), SHA256_PREFIX_2_V1
                )
                self.iterated_paths.append(path)
                self.chunks[path] = chunk
                yield path

        def __len__(self) -> int:
            return 1

        def __getitem__(self, path: str) -> bytes:
            self.read_paths.append(path)
            return self.chunks[path]

    additional_objects = OversizedObjects()
    with pytest.raises(
        MemoryStoreError,
        match="additional payload object set exceeds its hard item limit",
    ):
        writer_module._prepare_payload(
            store=None,
            head=HEAD_1,
            writer=None,
            record_kind="interaction_record",
            supplied={},
            additional_objects=additional_objects,
        )

    assert len(additional_objects.iterated_paths) == 4
    assert additional_objects.read_paths == additional_objects.iterated_paths[:3]


def test_v3_payload_preparation_rejects_duplicate_paths_before_second_value_lookup(
    monkeypatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.event_ledger_v3_store as writer_module
    from sfra_memory.canonical import content_digest
    from sfra_memory.payload_chunks import SHA256_PREFIX_2_V1, payload_chunk_path

    monkeypatch.setattr(writer_module, "_MAX_V3_INPUT_MAPPING_ITEMS", 3)

    class DuplicatePathMapping(Mapping):
        def __init__(self) -> None:
            self.read_paths: list[str] = []
            self.chunk = b"synthetic-chunk"
            self.path = payload_chunk_path(
                "interactions", content_digest(self.chunk), SHA256_PREFIX_2_V1
            )

        def __iter__(self):
            yield self.path
            yield self.path

        def __len__(self) -> int:
            return 1

        def __getitem__(self, path: str) -> bytes:
            self.read_paths.append(path)
            return self.chunk

    additional_objects = DuplicatePathMapping()
    with pytest.raises(
        MemoryStoreError,
        match="additional payload object mapping contains a duplicate path",
    ):
        writer_module._prepare_payload(
            store=None,
            head=HEAD_1,
            writer=None,
            record_kind="interaction_record",
            supplied={},
            additional_objects=additional_objects,
        )

    assert additional_objects.read_paths == [additional_objects.path]





def test_v3_high_level_artifact_copies_nested_payload_metadata_before_lookup() -> None:
    from collections.abc import Mapping

    class UntrustedPayloadMetadata(Mapping):
        def __iter__(self):
            yield "media_type"

        def __len__(self):
            return 1

        def __getitem__(self, key):
            if key != "media_type":
                raise KeyError(key)
            return "application/octet-stream"

        def get(self, key, default=None):
            raise AssertionError(
                "caller-controlled nested Mapping.get must not be invoked"
            )

    port = _candidate_port()
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": "2026-12-13T12:00:00Z",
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
        "payload": UntrustedPayloadMetadata(),
    }

    result = MemoryStore(port).append_artifact_payload_v3(
        artifact,
        b"synthetic nested metadata payload",
        event_id="store-v3-nested-artifact-payload-mapping",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=artifact["created_at"],
    )

    persisted = json.loads(port.read_file(result.commit_sha, result.object_path))
    assert persisted["payload"]["media_type"] == "application/octet-stream"
    assert result.commit_sha == port.head


def test_v3_high_level_artifact_bounds_nested_payload_metadata_mapping(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_V3_HIGH_LEVEL_INPUT_MAPPING_ITEMS", 3)

    class OversizedPayloadMetadata(Mapping):
        def __init__(self):
            self.iterated = []
            self.read = []
            self.get_called = False

        def __iter__(self):
            for index in range(100):
                key = "media_type" if index == 0 else f"extra-{index}"
                self.iterated.append(key)
                yield key

        def __len__(self):
            return 1

        def __getitem__(self, key):
            self.read.append(key)
            return "application/octet-stream" if key == "media_type" else "ignored"

        def get(self, key, default=None):
            self.get_called = True
            raise AssertionError("caller-controlled nested Mapping.get must not run")

    metadata = OversizedPayloadMetadata()
    port = _candidate_port()
    original_head = port.head
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": "2026-12-13T12:00:00Z",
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
        "payload": metadata,
    }

    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the configured object member-count limit",
    ):
        MemoryStore(port).append_artifact_payload_v3(
            artifact,
            b"synthetic nested metadata payload",
            event_id="store-v3-nested-artifact-payload-mapping-bound",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=artifact["created_at"],
        )

    assert metadata.iterated == [
        "media_type",
        "extra-1",
        "extra-2",
        "extra-3",
    ]
    assert metadata.read == ["media_type", "extra-1", "extra-2"]
    assert metadata.get_called is False
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_high_level_record_mapping_bounds_aggregate_utf8_key_bytes_before_lookup(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "MAX_BLOB_BYTES", 40)
    first_key = "é" * 10
    second_key = "b" * 10

    class OversizedKeys(Mapping):
        def __init__(self) -> None:
            self.read_keys: list[str] = []

        def __iter__(self):
            yield first_key
            yield second_key

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key: str) -> str:
            self.read_keys.append(key)
            return "synthetic"

    record = OversizedKeys()
    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the single-object size limit",
    ):
        store_module._copy_v3_high_level_record_mapping(record)

    assert record.read_keys == [first_key]


def test_v3_high_level_record_mapping_rejects_non_nfc_key_before_lookup() -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    class NonCanonicalKeys(Mapping):
        def __init__(self) -> None:
            self.read_keys: list[str] = []

        def __iter__(self):
            yield "e\u0301"

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key: str) -> str:
            self.read_keys.append(key)
            return "synthetic"

    record = NonCanonicalKeys()
    with pytest.raises(
        MemoryStoreError,
        match="record mapping contains a non-canonical top-level key",
    ):
        store_module._copy_v3_high_level_record_mapping(record)

    assert record.read_keys == []


def test_v3_direct_record_mapping_bounds_aggregate_utf8_key_bytes_before_lookup(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.event_ledger_v3_store as writer_module

    monkeypatch.setattr(writer_module, "MAX_BLOB_BYTES", 40)
    first_key = "é" * 10
    second_key = "b" * 10

    class OversizedRecord(Mapping):
        def __init__(self):
            self.read_keys: list[str] = []

        def __iter__(self):
            yield first_key
            yield second_key

        def __len__(self):
            return 1

        def __getitem__(self, key):
            self.read_keys.append(key)
            return "synthetic"

    record = OversizedRecord()
    port = _candidate_port()
    original_head = port.head
    with pytest.raises(MemoryStoreError, match="record exceeds the single-object size limit"):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id="store-v3-utf8-key-preflight",
            actor_type="user",
            actor_id="synthetic-test",
            created_at="2026-12-13T12:00:00Z",
            target_type="interaction",
        )

    assert record.read_keys == [first_key]
    assert port.head == original_head
    assert port.commits == 0


def test_v3_payload_preparation_rejects_overlong_path_before_value_lookup() -> None:
    from collections.abc import Mapping
    import sfra_memory.event_ledger_v3_store as writer_module

    class OversizedPath(str):
        def __len__(self):
            raise AssertionError("caller-overridden __len__ must not run")

    class OversizedObjects(Mapping):
        def __init__(self):
            self.read_paths: list[str] = []

        def __iter__(self):
            yield OversizedPath("x" * 107)

        def __len__(self):
            return 1

        def __getitem__(self, path):
            self.read_paths.append(path)
            raise AssertionError("overlong path must fail before value lookup")

    objects = OversizedObjects()
    with pytest.raises(
        MemoryStoreError,
        match="additional payload chunks must map bounded canonical paths",
    ):
        writer_module._prepare_payload(
            store=None,
            head=HEAD_1,
            writer=None,
            record_kind="interaction_record",
            supplied={},
            additional_objects=objects,
        )
    assert objects.read_paths == []


def test_v3_payload_preparation_rejects_noncanonical_path_before_value_lookup() -> None:
    from collections.abc import Mapping
    import sfra_memory.event_ledger_v3_store as writer_module

    class NonCanonicalObjects(Mapping):
        def __init__(self):
            self.lookups: list[str] = []

        def __iter__(self):
            yield "memory/v1/interactions/chunks/not-canonical.bin"

        def __len__(self):
            return 1

        def __getitem__(self, path):
            self.lookups.append(path)
            raise AssertionError("non-canonical path must fail before value lookup")

    objects = NonCanonicalObjects()
    with pytest.raises(
        MemoryStoreError,
        match="additional payload chunks must use canonical paths in their record namespace",
    ):
        writer_module._prepare_payload(
            store=None,
            head=HEAD_1,
            writer=None,
            record_kind="interaction_record",
            supplied={},
            additional_objects=objects,
        )
    assert objects.lookups == []


def test_v3_payload_preparation_bounds_aggregate_additional_object_bytes(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.event_ledger_v3_store as writer_module

    monkeypatch.setattr(writer_module, "_MAX_ARTIFACT_BYTES", 32)

    class GeneratedChunks(Mapping):
        def __init__(self):
            self.read_paths: list[str] = []

        def __iter__(self):
            for index in range(3):
                digest = f"{index:064x}"
                yield (
                    "memory/v1/interactions/chunks/sha256/"
                    f"{digest[:2]}/{digest[2:]}.bin"
                )

        def __len__(self):
            return 3

        def __getitem__(self, path):
            self.read_paths.append(path)
            return b"x" * 20

    chunks = GeneratedChunks()
    with pytest.raises(
        MemoryStoreError,
        match="additional payload object set exceeds its aggregate byte limit",
    ):
        writer_module._prepare_payload(
            store=None,
            head=HEAD_1,
            writer=None,
            record_kind="interaction_record",
            supplied={},
            additional_objects=chunks,
        )
    assert len(chunks.read_paths) == 2


def test_v3_payload_preparation_normalizes_string_subclass_paths_before_duplicate_check() -> None:
    from collections.abc import Mapping
    from sfra_memory.canonical import content_digest
    from sfra_memory.event_ledger_v3_store import _prepare_payload
    from sfra_memory.payload_chunks import SHA256_PREFIX_2_V1, payload_chunk_path

    chunk = b"synthetic canonical payload chunk"
    path_text = payload_chunk_path("interactions", content_digest(chunk), SHA256_PREFIX_2_V1)

    class HostilePath(str):
        def __hash__(self):
            return id(self)

        def __eq__(self, other):
            return self is other

        def __str__(self):
            raise AssertionError("path subclass __str__ must not be invoked")

    class DuplicateTextualPaths(Mapping):
        def __init__(self):
            self.first = HostilePath(path_text)
            self.second = HostilePath(path_text)
            self.lookups = []

        def __iter__(self):
            yield self.first
            yield self.second

        def __getitem__(self, key):
            self.lookups.append(key)
            return chunk

        def __len__(self):
            return 2

    additional = DuplicateTextualPaths()
    with pytest.raises(
        MemoryStoreError,
        match="additional payload object mapping contains a duplicate path",
    ):
        _prepare_payload(
            store=None,
            head=HEAD_1,
            writer=None,
            record_kind="interaction_record",
            supplied={},
            additional_objects=additional,
        )
    assert len(additional.lookups) == 1
    assert type(additional.lookups[0]) is str
    assert additional.lookups[0] == path_text


def test_v3_streaming_encoder_preflights_object_member_count_before_keys_materialization(monkeypatch):
    import builtins

    from sfra_memory import store as store_module

    monkeypatch.setattr(store_module, "_MAX_ARTIFACT_BYTES", 256)
    value = {f"field-{index}": 0 for index in range(64)}
    key_list_materializations = 0
    original_list = builtins.list

    def track_key_list_materialization(iterable=()):
        nonlocal key_list_materializations
        if type(iterable).__name__ == "dict_keys":
            key_list_materializations += 1
            raise AssertionError("object keys were materialized before size rejection")
        return original_list(iterable)

    monkeypatch.setattr(
        store_module,
        "list",
        track_key_list_materialization,
        raising=False,
    )

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript exceeds the configured total size limit",
    ):
        original_list(
            store_module._iter_canonical_json_bytes(
                value,
                maximum_bytes=store_module._MAX_ARTIFACT_BYTES,
            )
        )

    assert key_list_materializations == 0


def test_v3_streaming_encoder_rejects_list_size_mutation_during_pass():
    from sfra_memory import store as store_module
    from sfra_memory.store import _CanonicalJSONContainerMutationError

    value = [1]
    fragments = iter(store_module._iter_canonical_json_bytes(value))
    assert next(fragments) == b"["

    value.append(2)
    with pytest.raises(
        _CanonicalJSONContainerMutationError,
        match="array changed size during canonical JSON serialization",
    ):
        list(fragments)


def test_v3_streaming_encoder_preflights_aggregate_key_bytes_before_keys_materialization(monkeypatch):
    import builtins

    from sfra_memory import store as store_module

    monkeypatch.setattr(store_module, "_MAX_ARTIFACT_BYTES", 256)
    # A single enormous key can exceed the entire object budget even when the
    # member count is one; reject it without allocating the keys list.
    value = {"k" * 1024: 0}
    key_list_materializations = 0
    original_list = builtins.list

    def track_key_list_materialization(iterable=()):
        nonlocal key_list_materializations
        if type(iterable).__name__ == "dict_keys":
            key_list_materializations += 1
            raise AssertionError("object keys were materialized before size rejection")
        return original_list(iterable)

    monkeypatch.setattr(
        store_module,
        "list",
        track_key_list_materialization,
        raising=False,
    )

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript exceeds the configured total size limit",
    ):
        original_list(
            store_module._iter_canonical_json_bytes(
                value,
                maximum_bytes=store_module._MAX_ARTIFACT_BYTES,
            )
        )

    assert key_list_materializations == 0


def test_v3_streaming_encoder_rejects_cyclic_builtin_containers_without_walking_to_size_cap() -> None:
    from sfra_memory import store as store_module
    from sfra_memory.canonical import CanonicalizationError

    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic

    with pytest.raises(CanonicalizationError, match="circular JSON container reference"):
        list(store_module._iter_canonical_json_bytes(cyclic, maximum_bytes=20 * 1024 * 1024))


def test_v3_streaming_encoder_allows_shared_acyclic_containers():
    from sfra_memory import store as store_module

    shared = {"nested": ["value", {"number": 7}]}
    value = [shared, shared]

    assert b"".join(
        store_module._iter_canonical_json_bytes(value)
    ) == canonical_json_bytes(value)


def test_v3_streaming_encoder_rejects_cyclic_list_containers():
    from sfra_memory import store as store_module
    from sfra_memory.canonical import CanonicalizationError

    cyclic = []
    cyclic.append(cyclic)

    with pytest.raises(
        CanonicalizationError,
        match="circular JSON container reference",
    ):
        list(store_module._iter_canonical_json_bytes(cyclic, maximum_bytes=1024))


def test_v3_streaming_encoder_sorts_string_subclass_keys_by_builtin_value():
    from sfra_memory import store as store_module

    class OrderedKey(str):
        def __lt__(self, other):
            raise AssertionError("string subclass __lt__ must not control canonical key order")

        def __str__(self):
            raise AssertionError("string subclass __str__ must not control canonical key order")

    value = {
        OrderedKey("zeta"): 1,
        OrderedKey("alpha"): 2,
    }

    assert b"".join(
        store_module._iter_canonical_json_bytes(value)
    ) == b'{"alpha":2,"zeta":1}'



def test_v3_streaming_encoder_rejects_dict_key_mutation_during_pass() -> None:
    from sfra_memory import store as store_module
    from sfra_memory.store import _CanonicalJSONContainerMutationError

    value = {"before": 1}
    fragments = iter(store_module._iter_canonical_json_bytes(value))
    assert next(fragments) == b"{"

    value.pop("before")
    value["after"] = 1
    with pytest.raises(
        _CanonicalJSONContainerMutationError,
        match="object keys or values changed during canonical JSON serialization",
    ):
        list(fragments)




def test_v3_streaming_encoder_preflights_large_integer_before_decimal_materialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import store as store_module

    oversized = 10**1024
    original_dumps = store_module.json.dumps

    def reject_integer_materialization(value, *args, **kwargs):
        if isinstance(value, int) and not isinstance(value, bool):
            raise AssertionError(
                "oversized integer reached decimal-string materialization"
            )
        return original_dumps(value, *args, **kwargs)

    monkeypatch.setattr(store_module.json, "dumps", reject_integer_materialization)
    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the configured object size limit",
    ):
        list(
            store_module._iter_canonical_json_bytes(
                oversized,
                maximum_bytes=256,
                maximum_bytes_error="record exceeds the configured object size limit",
            )
        )


def _prepare_v3_typed_assignment_target(target_type: str):
    """Build a synthetic exact-commit Registry target and enable one typed facet."""
    assert target_type in {"entity", "relation"}
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    _install_candidate_knowledge_schema(port)
    snapshot = port.snapshots[port.head]

    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(snapshot[taxonomy_path])
    facet = next(item for item in taxonomy["facets"] if item.get("facet_id") == "artifact.kind")
    facet["applies_to"] = sorted(set(facet["applies_to"]) | {target_type})
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)
    snapshot[taxonomy_path] = taxonomy_bytes

    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(snapshot[catalogue_path])
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    snapshot[catalogue_path] = canonical_json_bytes(catalogue)

    assignment_schema_path = "memory/v1/schemas/facet-assignment.schema.json"
    assignment_schema = json.loads(snapshot[assignment_schema_path])
    target_schema = assignment_schema["properties"]["target"]
    target_schema["properties"]["target_type"] = {"enum": ["artifact", target_type]}
    # Historical records may omit this field or carry null. Candidate V3 Store
    # applies a stricter new-write contract without changing the historical schema.
    target_schema["required"] = [
        field for field in target_schema["required"] if field != "content_hash"
    ]
    target_schema["properties"]["content_hash"]["type"] = ["string", "null"]
    snapshot[assignment_schema_path] = canonical_json_bytes(assignment_schema)

    store = MemoryStore(port)
    entity = _candidate_entity_record(
        "sfra",
        "person",
        f"fixture/content-hash/{target_type}/entity-a",
        "Synthetic assignment target Entity A",
    )
    entity_result = store.append_record_v3(
        entity,
        record_kind="knowledge_record",
        event_id=f"content-hash-{target_type}-entity-a",
        actor_type="system",
        actor_id="synthetic-content-hash-test",
        created_at=entity["created_at"],
        target_type="entity",
    )

    if target_type == "entity":
        return port, store, taxonomy_sha, entity, entity["body"]["entity"]["entity_id"], entity_result.object_sha256

    second_entity = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/content-hash/relation/entity-b",
        "Synthetic assignment target Entity B",
    )
    store.append_record_v3(
        second_entity,
        record_kind="knowledge_record",
        event_id="content-hash-relation-entity-b",
        actor_type="system",
        actor_id="synthetic-content-hash-test",
        created_at=second_entity["created_at"],
        target_type="entity",
    )
    relation = _candidate_relation_record(
        "supports",
        entity["body"]["entity"]["entity_id"],
        second_entity["body"]["entity"]["entity_id"],
        {"scope": "synthetic-content-hash-target"},
    )
    relation["created_at"] = "2026-12-13T00:01:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")
    relation_result = store.append_record_v3(
        relation,
        record_kind="knowledge_record",
        event_id="content-hash-relation-record",
        actor_type="system",
        actor_id="synthetic-content-hash-test",
        created_at=relation["created_at"],
        target_type="relation",
    )
    return port, store, taxonomy_sha, relation, relation["body"]["relation"]["relation_id"], relation_result.object_sha256


def test_v3_public_auditor_rejects_relation_before_later_endpoint_entity(
    monkeypatch,
) -> None:
    from sfra_memory.event_ledger import (
        EventLedgerStreamAuditError,
        audit_event_ledger_stream,
    )

    port = _candidate_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)

    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/auditor-relation-order-a",
        "Synthetic relation-order endpoint A",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/auditor-relation-order-b",
        "Synthetic relation-order endpoint B",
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

    first = append_knowledge(
        entity_a,
        "auditor-relation-order-entity-a",
        "entity",
    )
    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "synthetic-relation-order-regression"},
    )

    # Simulate a tampered historical append path that omitted the Store's
    # endpoint-membership guard. The public Auditor must independently reject
    # the relation even though its target Entity appears later in the final
    # snapshot, after the relation event.
    monkeypatch.setattr(
        store,
        "_validate_candidate_entity_registry_append",
        lambda *_args, **_kwargs: None,
    )
    relation_result = append_knowledge(
        relation,
        "auditor-relation-order-before-entity-b",
        "relation",
    )
    later_entity = append_knowledge(
        entity_b,
        "auditor-relation-order-entity-b",
        "entity",
    )

    assert (first.sequence, relation_result.sequence, later_entity.sequence) == (1, 2, 3)
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="relation endpoint entities must appear earlier in the EventLedger",
    ):
        audit_event_ledger_stream(
            port,
            later_entity.commit_sha,
            page_size=1,
        )


@pytest.mark.parametrize("target_type", ["entity", "relation"])
@pytest.mark.parametrize(
    "hash_case",
    ["mismatched", "missing", "null"],
    ids=["mismatched-revision", "missing-hash", "null-hash"],
)
def test_v3_new_typed_assignment_requires_exact_registry_revision_hash(
    target_type: str,
    hash_case: str,
) -> None:
    port, store, taxonomy_sha, _target_record, target_id, correct_hash = (
        _prepare_v3_typed_assignment_target(target_type)
    )
    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T00:02:00Z",
    )
    assignment["target"].update({
        "target_type": target_type,
        "target_id": target_id,
    })
    if hash_case == "mismatched":
        assignment["target"]["content_hash"] = "sha256:" + ("f" * 64)
    elif hash_case == "null":
        assignment["target"]["content_hash"] = None
    else:
        assignment["target"].pop("content_hash", None)
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)

    with pytest.raises(
        MemorySchemaError,
        match=rf"candidate facet assignment {target_type} target content hash does not match an exact knowledge registry revision",
    ):
        store.append_record_v3(
            **_v3_assignment_args(
                assignment,
                f"content-hash-{target_type}-{hash_case}",
            )
        )

    assert correct_hash.startswith("sha256:")
    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


def test_v3_typed_assignment_accepts_hash_of_prior_immutable_relation_revision() -> None:
    port, store, taxonomy_sha, original, relation_id, original_hash = (
        _prepare_v3_typed_assignment_target("relation")
    )
    relation_body = original["body"]["relation"]
    revised = _candidate_relation_record(
        relation_body["relation_type"],
        relation_body["source_entity_id"],
        relation_body["target_entity_id"],
        relation_body["qualifiers"],
    )
    revised["created_at"] = "2026-12-13T00:06:00Z"
    revised["body"]["label"] = "Synthetic revised assignment target Relation"
    revised["body"]["content"] = "Synthetic revised Relation description."
    revised["supersedes"] = original["record_id"]
    revised["record_id"] = logical_record_id(revised, "record_id")
    latest = store.append_record_v3(
        revised,
        record_kind="knowledge_record",
        event_id="content-hash-relation-revision",
        actor_type="system",
        actor_id="synthetic-content-hash-test",
        created_at=revised["created_at"],
        target_type="relation",
    )
    assert latest.object_sha256 != original_hash

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T00:07:00Z",
    )
    assignment["target"].update({
        "target_type": "relation",
        "target_id": relation_id,
        "content_hash": original_hash,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    args = _v3_assignment_args(
        assignment,
        "content-hash-prior-immutable-relation-revision",
    )
    appended = store.append_record_v3(**args)
    assert appended.idempotent_replay is False
    replayed = store.append_record_v3(**args)
    assert replayed.idempotent_replay is True
    assert replayed.commit_sha == appended.commit_sha
    assert replayed.event_sha256 == appended.event_sha256

    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    selected = MemoryReader(port).query_knowledge_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        limit=10,
        commit_sha=appended.commit_sha,
    )
    assert selected["memory_commit_sha"] == appended.commit_sha
    assert selected["total_matches"] == 1
    assert selected["results"][0]["record"]["record_id"] == original["record_id"]
    assert selected["results"][0]["facet_assignments"] == [assignment]

    audited = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.facet_assignment_events_verified == 1
    assert audited.orphan_facet_assignment_reference_count == 0


def test_v3_typed_assignment_accepts_hash_of_prior_immutable_entity_revision() -> None:
    port, store, taxonomy_sha, original, entity_id, original_hash = (
        _prepare_v3_typed_assignment_target("entity")
    )
    revised = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/content-hash/entity/entity-a",
        "Synthetic assignment target Entity A revised",
        supersedes=original["record_id"],
    )
    revised["created_at"] = "2026-12-13T00:03:00Z"
    revised["record_id"] = logical_record_id(revised, "record_id")
    latest = store.append_record_v3(
        revised,
        record_kind="knowledge_record",
        event_id="content-hash-entity-a-revision",
        actor_type="system",
        actor_id="synthetic-content-hash-test",
        created_at=revised["created_at"],
        target_type="entity",
    )
    assert latest.object_sha256 != original_hash

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T00:04:00Z",
    )
    assignment["target"].update({
        "target_type": "entity",
        "target_id": entity_id,
        "content_hash": original_hash,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    args = _v3_assignment_args(
        assignment,
        "content-hash-prior-immutable-revision",
    )
    appended = store.append_record_v3(**args)
    assert appended.idempotent_replay is False
    replayed = store.append_record_v3(**args)
    assert replayed.idempotent_replay is True
    assert replayed.commit_sha == appended.commit_sha
    assert replayed.event_sha256 == appended.event_sha256

    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    selected = MemoryReader(port).query_knowledge_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        limit=10,
        commit_sha=appended.commit_sha,
    )
    assert selected["memory_commit_sha"] == appended.commit_sha
    assert selected["total_matches"] == 1
    assert selected["results"][0]["record"]["record_id"] == original["record_id"]
    assert selected["results"][0]["facet_assignments"] == [assignment]

    audited = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 3
    assert audited.facet_assignment_events_verified == 1
    assert audited.orphan_facet_assignment_reference_count == 0


def test_v3_typed_relation_assignment_accepts_hash_of_prior_immutable_revision() -> None:
    port, store, taxonomy_sha, original, relation_id, original_hash = (
        _prepare_v3_typed_assignment_target("relation")
    )
    relation_body = original["body"]["relation"]
    revised = _candidate_relation_record(
        relation_body["relation_type"],
        relation_body["source_entity_id"],
        relation_body["target_entity_id"],
        relation_body["qualifiers"],
        supersedes=original["record_id"],
    )
    revised["created_at"] = "2026-12-13T00:03:00Z"
    revised["record_id"] = logical_record_id(revised, "record_id")
    latest = store.append_record_v3(
        revised,
        record_kind="knowledge_record",
        event_id="content-hash-relation-revision",
        actor_type="system",
        actor_id="synthetic-content-hash-test",
        created_at=revised["created_at"],
        target_type="relation",
    )
    assert latest.object_sha256 != original_hash

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T00:04:00Z",
    )
    assignment["target"].update({
        "target_type": "relation",
        "target_id": relation_id,
        "content_hash": original_hash,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    args = _v3_assignment_args(assignment, "content-hash-prior-relation-revision")
    appended = store.append_record_v3(**args)
    assert appended.idempotent_replay is False
    replayed = store.append_record_v3(**args)
    assert replayed.idempotent_replay is True
    assert replayed.commit_sha == appended.commit_sha
    assert replayed.event_sha256 == appended.event_sha256

    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    selected = MemoryReader(port).query_knowledge_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        limit=10,
        commit_sha=appended.commit_sha,
    )
    assert selected["memory_commit_sha"] == appended.commit_sha
    assert selected["total_matches"] == 1
    assert selected["results"][0]["record"]["record_id"] == original["record_id"]
    assert selected["results"][0]["facet_assignments"] == [assignment]

    audited = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.facet_assignment_events_verified == 1
    assert audited.orphan_facet_assignment_reference_count == 0


@pytest.mark.parametrize("target_type", ["entity", "relation"])
@pytest.mark.parametrize(
    "hash_case",
    ["missing", "null", "mismatched"],
    ids=["legacy-absent-hash", "legacy-null-hash", "mismatched-hash"],
)
def test_v3_reader_binds_typed_registry_assignments_to_exact_revision(
    target_type: str,
    hash_case: str,
    monkeypatch,
) -> None:
    from sfra_memory.reader import MemoryReadError, MemoryReader

    port, store, taxonomy_sha, target_record, target_id, correct_hash = (
        _prepare_v3_typed_assignment_target(target_type)
    )
    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T00:06:00Z",
    )
    assignment["target"].update({
        "target_type": target_type,
        "target_id": target_id,
    })
    if hash_case == "mismatched":
        assignment["target"]["content_hash"] = "sha256:" + ("f" * 64)
    elif hash_case == "null":
        assignment["target"]["content_hash"] = None
    else:
        assignment["target"].pop("content_hash", None)
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")

    # Model an immutable historical assignment that predates the V3 strict
    # writer contract. The Reader must still enforce every non-null hash.
    monkeypatch.setattr(
        store,
        "_validate_candidate_entity_registry_append",
        lambda *_args, **_kwargs: None,
    )
    appended = store.append_record_v3(
        **_v3_assignment_args(
            assignment,
            f"content-hash-reader-{target_type}-{hash_case}",
        )
    )
    reader = MemoryReader(port)

    if hash_case == "mismatched":
        with pytest.raises(
            MemoryReadError,
            match=rf"v2 {target_type} facet assignment content hash does not match an exact Registry revision",
        ):
            reader.list_entity_registry(commit_sha=appended.commit_sha)
        return

    snapshot = reader._entity_registry_snapshot(appended.commit_sha)
    attached = [
        item
        for item in snapshot["item_by_record_id"].values()
        if assignment in item["facet_assignments"]
    ]
    assert len(attached) == 1
    assert attached[0]["record"]["record_id"] == target_record["record_id"]
    assert attached[0]["object_sha256"] == correct_hash


@pytest.mark.parametrize("target_type", ["entity", "relation"])
@pytest.mark.parametrize(
    "hash_case",
    ["missing", "null", "mismatched", "valid"],
    ids=["legacy-absent-hash", "legacy-null-hash", "mismatched-hash", "valid-entity-relation-revision"],
)
def test_v3_auditor_preserves_legacy_optional_target_hash_and_rejects_mismatch(
    target_type: str,
    hash_case: str,
    monkeypatch,
) -> None:
    from sfra_memory.event_ledger import (
        EventLedgerStreamAuditError,
        audit_event_ledger_stream,
    )

    port, store, taxonomy_sha, _target_record, target_id, correct_hash = (
        _prepare_v3_typed_assignment_target(target_type)
    )
    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T00:05:00Z",
    )
    assignment["target"].update({
        "target_type": target_type,
        "target_id": target_id,
    })
    if hash_case == "mismatched":
        assignment["target"]["content_hash"] = "sha256:" + ("f" * 64)
    elif hash_case == "null":
        assignment["target"]["content_hash"] = None
    elif hash_case == "valid":
        assignment["target"]["content_hash"] = correct_hash
    else:
        assignment["target"].pop("content_hash", None)
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")

    # Model an immutable assignment written by an older implementation. The
    # Auditor preserves absent/null legacy hashes but rejects incorrect non-null ones.
    monkeypatch.setattr(
        store,
        "_validate_candidate_entity_registry_append",
        lambda *_args, **_kwargs: None,
    )
    appended = store.append_record_v3(
        **_v3_assignment_args(
            assignment,
            f"content-hash-legacy-{target_type}-{hash_case}",
        )
    )
    assert correct_hash.startswith("sha256:")

    if hash_case == "mismatched":
        with pytest.raises(
            EventLedgerStreamAuditError,
            match=rf"facet assignment {target_type} target content hash does not match a prior Entity Registry revision",
        ):
            audit_event_ledger_stream(port, appended.commit_sha, page_size=1)
    else:
        audited = audit_event_ledger_stream(
            port,
            appended.commit_sha,
            page_size=1,
            scan_orphan_event_records=True,
            scan_orphan_facet_assignment_references=True,
            scan_catalogue_objects=True,
        )
        assert audited.complete is True
        assert audited.event_count == audited.verified_event_count
        assert audited.facet_assignment_events_verified == 1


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
        require_target_content_hash=False,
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
            require_target_content_hash=require_target_content_hash,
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


@pytest.mark.parametrize("target_type", ["entity", "relation"])
@pytest.mark.parametrize("validation_layer", ["store", "reader", "auditor"])
def test_v3_typed_assignment_rejects_revision_hash_from_another_stable_id(
    target_type: str,
    validation_layer: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory.event_ledger import EventLedgerStreamAuditError, audit_event_ledger_stream
    from sfra_memory.reader import MemoryReadError, MemoryReader

    port, store, taxonomy_sha, target_record, target_id, correct_hash = (
        _prepare_v3_typed_assignment_target(target_type)
    )

    if target_type == "entity":
        foreign_record = _candidate_entity_record(
            "sfra",
            "person",
            "fixture/content-hash/entity/foreign-stable-id",
            "Synthetic foreign assignment target Entity",
        )
    else:
        original_relation = target_record["body"]["relation"]
        foreign_record = _candidate_relation_record(
            original_relation["relation_type"],
            original_relation["source_entity_id"],
            original_relation["target_entity_id"],
            {"scope": "synthetic-foreign-stable-relation"},
        )
    foreign_record["created_at"] = "2026-12-13T00:03:00Z"
    foreign_record["record_id"] = logical_record_id(foreign_record, "record_id")
    foreign_id = foreign_record["body"][target_type][f"{target_type}_id"]
    assert foreign_id != target_id

    foreign_revision = store.append_record_v3(
        foreign_record,
        record_kind="knowledge_record",
        event_id=f"cross-target-hash-foreign-{target_type}",
        actor_type="system",
        actor_id="synthetic-cross-target-hash-test",
        created_at=foreign_record["created_at"],
        target_type=target_type,
    )
    foreign_hash = foreign_revision.object_sha256
    assert foreign_hash != correct_hash
    assert foreign_hash.startswith("sha256:")

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T00:04:00Z",
    )
    assignment["target"].update({
        "target_type": target_type,
        "target_id": target_id,
        "content_hash": foreign_hash,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    args = _v3_assignment_args(
        assignment,
        f"cross-target-hash-assignment-{target_type}-{validation_layer}",
    )

    if validation_layer == "store":
        before_head = port.head
        before_commits = port.commits
        before_snapshots = len(port.snapshots)
        with pytest.raises(
            MemorySchemaError,
            match=(
                rf"candidate facet assignment {target_type} target content hash "
                "does not match an exact knowledge registry revision"
            ),
        ):
            store.append_record_v3(**args)
        assert port.head == before_head
        assert port.commits == before_commits
        assert len(port.snapshots) == before_snapshots
        return

    # Simulate an immutable historical assignment written before the strict
    # typed revision-hash contract. Reader and Auditor must still reject a hash
    # that belongs to a different stable identity in the same Registry family.
    monkeypatch.setattr(
        store,
        "_validate_candidate_entity_registry_append",
        lambda *_args, **_kwargs: None,
    )
    appended = store.append_record_v3(**args)

    if validation_layer == "reader":
        with pytest.raises(
            MemoryReadError,
            match=(
                rf"v2 {target_type} facet assignment content hash does not match "
                "an exact Registry revision"
            ),
        ):
            MemoryReader(port).list_entity_registry(commit_sha=appended.commit_sha)
        return

    with pytest.raises(
        EventLedgerStreamAuditError,
        match=(
            rf"facet assignment {target_type} target content hash does not match "
            "a prior Entity Registry revision"
        ),
    ):
        audit_event_ledger_stream(port, appended.commit_sha, page_size=1)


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


def test_v3_competing_cardinality_one_assignment_reloads_lineage_before_retry() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    first_store = MemoryStore(port)

    losing_assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-13T04:20:00Z",
    )
    winning_assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.two",
        created_at="2026-12-13T04:20:01Z",
    )
    losing_event_id = "store-v3-cardinality-race-loser"
    winning_event_id = "store-v3-cardinality-race-winner"

    original_commit_files = port.commit_files
    race = {"pending": True, "winner": None, "commit_attempts": 0}

    def competing_commit_files(updates, *, expected_head, message, branch=BRANCH):
        race["commit_attempts"] += 1
        if race["pending"]:
            race["pending"] = False
            # The competing writer reads the same pre-assignment HEAD and wins
            # the first immutable commit. It writes a different value in the
            # same target/facet cardinality-one group.
            race["winner"] = MemoryStore(port).append_record_v3(
                **_v3_assignment_args(
                    winning_assignment,
                    winning_event_id,
                )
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
        match="candidate facet assignment failed taxonomy, cardinality or review validation",
    ):
        first_store.append_record_v3(
            **_v3_assignment_args(
                losing_assignment,
                losing_event_id,
            )
        )

    winner = race["winner"]
    assert winner is not None
    assert winner.sequence == 1
    assert winner.commit_sha == port.head
    assert race["commit_attempts"] == 2  # stale loser, successful nested winner
    assert port.commits == 1
    assert len(port.snapshots) == 2
    assert port.force_used is False

    final_snapshot = port.snapshots[winner.commit_sha]
    event_head = json.loads(final_snapshot[EVENT_LEDGER_HEAD_PATH])
    lineage_head = json.loads(final_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    assert event_head["event_count"] == 1
    assert event_head["sequence"] == 1
    assert lineage_head["event_count"] == 1
    assert lineage_head["assignment_event_count"] == 1
    lineage_root_bytes = final_snapshot[lineage_head["lineage_root_path"]]
    assert content_digest(lineage_root_bytes) == lineage_head["lineage_root_sha256"]
    lineage_root = json.loads(lineage_root_bytes)
    assert lineage_root["cardinality_group_count"] == 1
    assert lineage_head["event_ledger_root_sha256"] == event_head["root_sha256"]

    losing_object_sha = content_digest(canonical_json_bytes(losing_assignment))
    losing_object_path = (
        "memory/v1/objects/sha256/"
        + losing_object_sha.split(":", 1)[1]
        + ".json"
    )
    assert port.read_file(winner.commit_sha, losing_object_path) is None
    assert port.read_file(winner.commit_sha, winner.object_path) == canonical_json_bytes(
        winning_assignment
    )

    audited = audit_event_ledger_stream(
        port,
        winner.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 1
    assert audited.facet_assignment_events_verified == 1
    assert audited.facet_assignment_cardinality_groups_verified == 1
    assert audited.orphan_facet_assignment_reference_count == 0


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
        # Python considers True == 1, but these are distinct JSON scalar types.
        lambda item: item.update({"schema_version": True}),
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


@pytest.mark.parametrize(
    ("payload_damage", "expected_error"),
    [
        (
            "missing",
            "candidate EventRecord-referenced payload object is missing at its exact commit",
        ),
        (
            "digest",
            "candidate EventRecord-referenced payload object digest mismatch",
        ),
    ],
)
def test_v3_taxonomy_proposal_replays_non_taxonomy_payload_objects_before_commit(
    payload_damage: str,
    expected_error: str,
) -> None:
    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    interaction = sample_interaction(content="ordinary EventRecord payload preflight")
    appended = store.append_interaction_record_v3(
        interaction,
        event_id=f"store-v3-taxonomy-payload-preflight-{payload_damage}",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=interaction["created_at"],
    )
    event = json.loads(
        port.read_file(
            appended.commit_sha,
            event_record_path(appended.event_sha256),
        )
    )
    payload_path = event_payload_object_path(event["payload_sha256"])
    payload_bytes = port.read_file(appended.commit_sha, payload_path)
    assert payload_bytes is not None
    assert content_digest(payload_bytes) == event["payload_sha256"]

    # Model corruption only in a new immutable descendant. The original
    # append commit must continue to expose its exact payload bytes.
    if payload_damage == "missing":
        before_head = port.commit_files(
            {},
            expected_head=appended.commit_sha,
            message="synthetic descendant missing ordinary EventRecord payload",
            remove_paths=(payload_path,),
        )
        assert port.read_file(before_head, payload_path) is None
    else:
        before_head = port.commit_files(
            {payload_path: b'{"corrupt":true}'},
            expected_head=appended.commit_sha,
            message="synthetic descendant with corrupt ordinary EventRecord payload",
        )
        assert port.read_file(before_head, payload_path) == b'{"corrupt":true}'
    assert before_head != appended.commit_sha
    assert port.read_file(appended.commit_sha, payload_path) == payload_bytes
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    initial_raw = port.read_file(before_head, "memory/v1/taxonomy/core-v1.json")
    assert initial_raw is not None
    proposal_time = "2026-12-13T04:50:00Z"
    proposal = json.loads(initial_raw)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic proposal after ordinary payload corruption.",
        "review": None,
    })

    with pytest.raises(MemoryStoreError, match=expected_error):
        store.propose_taxonomy_v3(
            proposal,
            event_id=f"store-v3-taxonomy-payload-preflight-proposal-{payload_damage}",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=proposal_time,
        )

    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


@pytest.mark.parametrize(
    ("event_change", "expected_error"),
    [
        (
            "event_type",
            "candidate EventRecord event type is inconsistent with its record kind",
        ),
        (
            "target",
            "candidate EventRecord payload record type or logical identity does not match its event target",
        ),
    ],
)
def test_v3_taxonomy_payload_preflight_rejects_event_type_and_target_mismatch(
    event_change: str,
    expected_error: str,
) -> None:
    from sfra_memory.event_ledger_v3_store import (
        _validate_non_taxonomy_event_payload_reference,
    )

    port = _candidate_port()
    _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    interaction = sample_interaction(content="event envelope identity preflight")
    appended = store.append_interaction_record_v3(
        interaction,
        event_id=f"store-v3-taxonomy-event-envelope-{event_change}",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=interaction["created_at"],
    )
    raw_event = port.read_file(
        appended.commit_sha,
        event_record_path(appended.event_sha256),
    )
    assert raw_event is not None
    event = json.loads(raw_event)
    taxonomy_bytes = port.read_file(
        appended.commit_sha,
        "memory/v1/taxonomy/core-v1.json",
    )
    assert taxonomy_bytes is not None
    taxonomy = json.loads(taxonomy_bytes)

    # First prove the persisted, untampered envelope and payload pass the same
    # exact-commit helper used by taxonomy proposal replay.
    validated, manifest_references = _validate_non_taxonomy_event_payload_reference(
        store,
        appended.commit_sha,
        event,
        timeline_taxonomy=taxonomy,
        timeline_taxonomy_digest=content_digest(taxonomy_bytes),
        payload_index=None,
        max_manifest_part_references=100_000,
    )
    assert manifest_references == 0
    assert validated["format"] == "sfra.interaction-record.v1"
    assert validated["interaction_id"] == event["target"]["target_id"]

    if event_change == "event_type":
        event["event_type"] = "knowledge_record_added"
    else:
        event["target"] = {
            "target_type": "interaction",
            "target_id": "sha256:" + "0" * 64,
        }

    with pytest.raises(MemoryStoreError, match=expected_error):
        _validate_non_taxonomy_event_payload_reference(
            store,
            appended.commit_sha,
            event,
            timeline_taxonomy=taxonomy,
            timeline_taxonomy_digest=content_digest(taxonomy_bytes),
            payload_index=None,
            max_manifest_part_references=100_000,
        )


@pytest.mark.parametrize(
    ("payload_damage", "expected_error"),
    [
        (
            "missing-chunk",
            "candidate exact-commit payload chunk is missing, corrupt or inconsistent with its location",
        ),
        (
            "missing-descriptor",
            "candidate payload location map/descriptor is invalid",
        ),
    ],
)
def test_v3_taxonomy_proposal_replays_chunked_payload_map_and_blobs_before_commit(
    payload_damage: str,
    expected_error: str,
) -> None:
    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    interaction = sample_interaction(content="x" * 300_000)

    appended = store.append_interaction_record_v3(
        interaction,
        event_id=f"store-v3-taxonomy-chunk-replay-{payload_damage}",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=interaction["created_at"],
    )
    event_raw = port.read_file(
        appended.commit_sha,
        event_record_path(appended.event_sha256),
    )
    assert event_raw is not None
    event = json.loads(event_raw)
    payload_raw = port.read_file(
        appended.commit_sha,
        event_payload_object_path(event["payload_sha256"]),
    )
    assert payload_raw is not None
    payload_record = json.loads(payload_raw)
    manifest = payload_record["transcript_payload"]
    assert manifest["parts"]
    part = manifest["parts"][0]

    catalogue_raw = port.read_file(
        appended.commit_sha,
        "memory/v1/catalogue/current.json",
    )
    assert catalogue_raw is not None
    writer = _load_v3_writer(
        store,
        appended.commit_sha,
        json.loads(catalogue_raw),
    )
    descriptor_sha = writer.location_descriptor_sha256(
        "interactions",
        part["sha256"],
    )
    assert descriptor_sha is not None
    descriptor_path = payload_chunk_location_object_path(descriptor_sha)

    if payload_damage == "missing-chunk":
        damaged_head = port.commit_files(
            {},
            expected_head=appended.commit_sha,
            message="synthetic descendant missing an indexed interaction chunk",
            remove_paths=(part["path"],),
        )
        assert port.read_file(damaged_head, part["path"]) is None
    else:
        damaged_head = port.commit_files(
            {descriptor_path: b'{"corrupt":true}'},
            expected_head=appended.commit_sha,
            message="synthetic descendant with a corrupt interaction location descriptor",
        )
        assert port.read_file(damaged_head, descriptor_path) == b'{"corrupt":true}'

    assert damaged_head != appended.commit_sha
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    initial_raw = port.read_file(
        damaged_head,
        "memory/v1/taxonomy/core-v1.json",
    )
    assert initial_raw is not None
    proposal_time = "2026-12-13T05:10:00Z"
    proposal = json.loads(initial_raw)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic proposal after chunked payload corruption.",
        "review": None,
    })

    with pytest.raises(MemoryStoreError, match=expected_error):
        store.propose_taxonomy_v3(
            proposal,
            event_id=f"store-v3-taxonomy-chunk-replay-proposal-{payload_damage}",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=proposal_time,
        )

    assert port.head == damaged_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


def test_v3_taxonomy_payload_preflight_applies_one_manifest_part_budget_across_history(
    monkeypatch,
) -> None:
    from sfra_memory.event_ledger_v3_store import (
        _validate_non_taxonomy_event_payload_reference,
    )

    port = _candidate_port()
    _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    interaction = sample_interaction(content="x" * 300_000)
    appended = store.append_interaction_record_v3(
        interaction,
        event_id="store-v3-taxonomy-manifest-part-budget",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=interaction["created_at"],
    )
    event_raw = port.read_file(
        appended.commit_sha,
        event_record_path(appended.event_sha256),
    )
    assert event_raw is not None
    event = json.loads(event_raw)
    payload_raw = port.read_file(
        appended.commit_sha,
        event_payload_object_path(event["payload_sha256"]),
    )
    assert payload_raw is not None
    payload_record = json.loads(payload_raw)
    assert payload_record["transcript_payload"]["parts"]

    # The helper must reject the occurrence count before resolving descriptors
    # or reading chunk blobs when the invocation has no remaining part budget.
    catalogue_raw = port.read_file(
        appended.commit_sha,
        "memory/v1/catalogue/current.json",
    )
    assert catalogue_raw is not None
    writer = _load_v3_writer(
        store,
        appended.commit_sha,
        json.loads(catalogue_raw),
    )
    root_bytes = port.read_file(
        appended.commit_sha,
        event_ledger_root_path(writer.root_sha256),
    )
    assert root_bytes is not None
    payload_index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        appended.commit_sha,
        root_bytes,
    )

    def unexpected_resolve(*_args, **_kwargs):
        raise AssertionError("payload descriptor resolution must not run after work-budget rejection")

    monkeypatch.setattr(payload_index, "resolve", unexpected_resolve)
    taxonomy_bytes = port.read_file(
        appended.commit_sha,
        "memory/v1/taxonomy/core-v1.json",
    )
    assert taxonomy_bytes is not None
    with pytest.raises(MemoryStoreError, match="manifest-part reference limit"):
        _validate_non_taxonomy_event_payload_reference(
            store,
            appended.commit_sha,
            event,
            timeline_taxonomy=json.loads(taxonomy_bytes),
            timeline_taxonomy_digest=content_digest(taxonomy_bytes),
            payload_index=payload_index,
            max_manifest_part_references=0,
        )


@pytest.mark.parametrize("target_type", ["entity", "relation"])
@pytest.mark.parametrize(
    ("target_case", "expected_error"),
    [
        pytest.param(
            "missing_target",
            "facet assignment .* target is missing from prior Entity Registry events",
            id="stable-id-must-already-exist",
        ),
        pytest.param(
            "mismatched_revision",
            "facet assignment .* target content hash does not match a prior Entity Registry revision",
            id="content-hash-must-match-exact-prior-revision",
        ),
        pytest.param("legacy_null_hash", None, id="legacy-null-hash-remains-readable"),
    ],
)
def test_v3_taxonomy_replay_revalidates_typed_assignment_registry_targets(
    monkeypatch,
    target_type: str,
    target_case: str,
    expected_error: str | None,
) -> None:
    from sfra_memory import event_ledger_v3_store as event_ledger_v3_store_module
    from sfra_memory.event_ledger_v3_store import (
        _preflight_taxonomy_snapshot_event_references,
    )

    (
        port,
        store,
        taxonomy_sha,
        _target_record,
        target_id,
        target_revision_sha,
    ) = _prepare_v3_typed_assignment_target(target_type)
    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T00:02:00Z",
    )
    assignment["target"].update({
        "target_type": target_type,
        "target_id": target_id,
        "content_hash": target_revision_sha,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    appended = store.append_record_v3(
        **_v3_assignment_args(
            assignment,
            f"taxonomy-replay-registry-target-{target_type}-{target_case}",
        )
    )

    catalogue_bytes = port.read_file(
        appended.commit_sha,
        "memory/v1/catalogue/current.json",
    )
    assert catalogue_bytes is not None
    writer = _load_v3_writer(
        store,
        appended.commit_sha,
        json.loads(catalogue_bytes),
    )

    original_validate_payload = (
        event_ledger_v3_store_module._validate_non_taxonomy_event_payload_reference
    )

    def tamper_replayed_assignment_target(
        candidate_store,
        commit_sha,
        event,
        **kwargs,
    ):
        payload_record, manifest_references = original_validate_payload(
            candidate_store,
            commit_sha,
            event,
            **kwargs,
        )
        metadata = event.get("metadata")
        if (
            isinstance(metadata, dict)
            and metadata.get("record_kind") == "facet_assignment"
        ):
            payload_record = dict(payload_record)
            target = dict(payload_record["target"])
            if target_case == "missing_target":
                target["target_id"] = f"missing-{target_type}-registry-target"
            elif target_case == "mismatched_revision":
                target["content_hash"] = "sha256:" + ("f" * 64)
            else:
                target["content_hash"] = None
            payload_record["target"] = target
        return payload_record, manifest_references

    monkeypatch.setattr(
        event_ledger_v3_store_module,
        "_validate_non_taxonomy_event_payload_reference",
        tamper_replayed_assignment_target,
    )

    if expected_error is not None:
        with pytest.raises(MemoryStoreError, match=expected_error):
            _preflight_taxonomy_snapshot_event_references(
                store,
                appended.commit_sha,
                writer,
            )
    else:
        (
            _referenced_paths,
            replayed_taxonomy,
            replayed_path,
            replayed_digest,
        ) = _preflight_taxonomy_snapshot_event_references(
            store,
            appended.commit_sha,
            writer,
        )
        assert replayed_taxonomy["taxonomy_id"] == "sfra.core"
        assert replayed_taxonomy["version"] == 1
        assert replayed_path == "memory/v1/taxonomy/core-v1.json"
        assert replayed_digest == taxonomy_sha


def test_taxonomy_activation_snapshot_comparison_rejects_json_type_coercion() -> None:
    import copy

    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_taxonomy_activation_preserves_review_snapshot,
    )

    for reviewed_value, activated_value in ((True, 1), (1, 1.0)):
        reviewed = {
            "format": "sfra.facet-taxonomy.v1",
            "schema_version": 1,
            "taxonomy_id": "sfra.core",
            "version": 2,
            "created_at": "2026-12-13T00:00:00Z",
            "status": "review",
            "review": None,
            "extension": {"typed_value": reviewed_value},
        }
        active = copy.deepcopy(reviewed)
        active["status"] = "active"
        active["review"] = {
            "reviewer": "synthetic-reviewer",
            "reviewed_at": "2026-12-13T01:00:00Z",
            "outcome": "approved",
        }
        active["extension"]["typed_value"] = activated_value

        # Python considers bool/int and int/float values equal in nested dicts,
        # but their canonical JSON representations are distinct.
        with pytest.raises(
            FacetValidationError,
            match="taxonomy activation changed the exact reviewed snapshot",
        ):
            validate_taxonomy_activation_preserves_review_snapshot(
                reviewed,
                active,
            )


@pytest.mark.parametrize(
    ("payload_damage", "expected_error"),
    [
        (
            "missing-chunk",
            "candidate exact-commit payload chunk is missing, corrupt or inconsistent with its location",
        ),
        (
            "missing-descriptor",
            "candidate payload location map/descriptor is invalid",
        ),
    ],
)
def test_v3_taxonomy_proposal_replays_chunked_artifact_payload_map_and_blobs_before_commit(
    payload_damage: str,
    expected_error: str,
) -> None:
    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    created_at = "2026-12-13T05:30:00Z"
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": created_at,
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {
            "component": "taxonomy-artifact-replay-test",
            "version": "1.0",
            "schema_version": 1,
        },
        "payload": {"media_type": "application/octet-stream"},
    }
    artifact_bytes = b"artifact replay integrity " + (b"A" * 300_000)
    appended = store.append_artifact_payload_v3(
        artifact,
        artifact_bytes,
        event_id=f"store-v3-taxonomy-artifact-chunk-replay-{payload_damage}",
        actor_type="system",
        actor_id="synthetic-reviewer",
        created_at=created_at,
    )

    event_raw = port.read_file(
        appended.commit_sha,
        event_record_path(appended.event_sha256),
    )
    assert event_raw is not None
    event = json.loads(event_raw)
    payload_raw = port.read_file(
        appended.commit_sha,
        event_payload_object_path(event["payload_sha256"]),
    )
    assert payload_raw is not None
    payload_record = json.loads(payload_raw)
    manifest = payload_record["payload"]
    assert manifest["parts"]
    part = manifest["parts"][0]

    catalogue_raw = port.read_file(
        appended.commit_sha,
        "memory/v1/catalogue/current.json",
    )
    assert catalogue_raw is not None
    writer = _load_v3_writer(
        store,
        appended.commit_sha,
        json.loads(catalogue_raw),
    )
    descriptor_sha = writer.location_descriptor_sha256(
        "artifacts",
        part["sha256"],
    )
    assert descriptor_sha is not None
    descriptor_path = payload_chunk_location_object_path(descriptor_sha)

    if payload_damage == "missing-chunk":
        damaged_head = port.commit_files(
            {},
            expected_head=appended.commit_sha,
            message="synthetic descendant missing an indexed Artifact payload chunk",
            remove_paths=(part["path"],),
        )
        assert port.read_file(damaged_head, part["path"]) is None
    else:
        damaged_head = port.commit_files(
            {descriptor_path: b'{"corrupt":true}'},
            expected_head=appended.commit_sha,
            message="synthetic descendant with a corrupt Artifact location descriptor",
        )
        assert port.read_file(damaged_head, descriptor_path) == b'{"corrupt":true}'

    assert damaged_head != appended.commit_sha
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    initial_raw = port.read_file(
        damaged_head,
        "memory/v1/taxonomy/core-v1.json",
    )
    assert initial_raw is not None
    proposal_time = "2026-12-13T05:31:00Z"
    proposal = json.loads(initial_raw)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic proposal after chunked Artifact payload corruption.",
        "review": None,
    })

    with pytest.raises(MemoryStoreError, match=expected_error):
        store.propose_taxonomy_v3(
            proposal,
            event_id=f"store-v3-taxonomy-artifact-chunk-replay-proposal-{payload_damage}",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at=proposal_time,
        )

    assert port.head == damaged_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots




def test_v3_taxonomy_proposal_replays_existing_interaction_event_before_commit(monkeypatch) -> None:
    from sfra_memory.event_ledger_payload_index import EventLedgerPayloadChunkIndex
    from sfra_memory.event_ledger_v3_store import (
        _load_v3_writer,
        _preflight_taxonomy_snapshot_event_references,
    )
    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    interaction = sample_interaction(content="x" * 300_000)
    appended = store.append_interaction_record_v3(
        interaction,
        event_id="store-v3-taxonomy-existing-chunked-interaction-replay",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=interaction["created_at"],
    )
    assert appended.commit_sha == port.head

    cache_state_before_clear: list[tuple[int, int]] = []
    cache_state_after_clear: list[tuple[int, int]] = []
    resolve_cache_state: list[tuple[int, int]] = []
    original_resolve = EventLedgerPayloadChunkIndex.resolve
    original_clear_cache = EventLedgerPayloadChunkIndex.clear_cache

    def track_resolve(self, *args, **kwargs):
        result = original_resolve(self, *args, **kwargs)
        resolve_cache_state.append(
            (len(self._payload_chunks.nodes), len(self._payload_chunks.refs))
        )
        return result

    def track_clear_cache(self):
        cache_state_before_clear.append(
            (len(self._payload_chunks.nodes), len(self._payload_chunks.refs))
        )
        original_clear_cache(self)
        cache_state_after_clear.append(
            (len(self._payload_chunks.nodes), len(self._payload_chunks.refs))
        )

    monkeypatch.setattr(EventLedgerPayloadChunkIndex, "resolve", track_resolve)
    monkeypatch.setattr(EventLedgerPayloadChunkIndex, "clear_cache", track_clear_cache)

    lineage_head_raw = port.read_file(
        appended.commit_sha,
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    )
    assert lineage_head_raw is not None
    lineage_head = json.loads(lineage_head_raw)
    event_head = json.loads(
        port.read_file(appended.commit_sha, EVENT_LEDGER_HEAD_PATH)
    )
    assert lineage_head["event_count"] == event_head["event_count"] == 1
    assert lineage_head["assignment_event_count"] == 0
    assert lineage_head["event_ledger_root_sha256"] == event_head["root_sha256"]
    lineage_root = json.loads(
        port.read_file(appended.commit_sha, lineage_head["lineage_root_path"])
    )
    assert lineage_root["assignment_event_count"] == 0

    def unexpected_assignment_history_scan(*_args, **_kwargs):
        pytest.fail(
            "taxonomy proposal must validate assignment absence in its bounded EventLedger replay, "
            "not perform a second full history scan"
        )

    monkeypatch.setattr(
        store,
        "_candidate_event_history_has_facet_assignments",
        unexpected_assignment_history_scan,
    )

    initial_raw = port.read_file(
        appended.commit_sha,
        "memory/v1/taxonomy/core-v1.json",
    )
    assert initial_raw is not None
    proposal_time = "2026-12-13T06:30:00Z"
    proposal = json.loads(initial_raw)
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic proposal after a valid chunked Interaction EventRecord.",
        "review": None,
    })

    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-proposal-after-chunked-interaction",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )

    assert proposed.commit_sha == port.head
    assert proposed.commit_sha != appended.commit_sha
    assert proposed.idempotent_replay is False
    assert resolve_cache_state
    assert any(nodes > 0 or refs > 0 for nodes, refs in resolve_cache_state)
    assert cache_state_before_clear
    assert all(state == (0, 0) for state in cache_state_after_clear)

    catalogue_raw = port.read_file(
        proposed.commit_sha,
        "memory/v1/catalogue/current.json",
    )
    assert catalogue_raw is not None
    writer = _load_v3_writer(store, proposed.commit_sha, json.loads(catalogue_raw))
    clear_count_before_second_replay = len(cache_state_after_clear)
    (
        referenced_paths,
        replayed_taxonomy,
        replayed_path,
        replayed_digest,
    ) = _preflight_taxonomy_snapshot_event_references(
        store,
        proposed.commit_sha,
        writer,
    )
    assert len(cache_state_after_clear) - clear_count_before_second_replay >= writer.event_count
    assert len(referenced_paths) == 2
    assert replayed_taxonomy["version"] == 2
    assert replayed_taxonomy["status"] == "review"
    assert replayed_path == proposed.object_path
    assert replayed_digest == proposed.object_sha256
    assert port.read_file(
        appended.commit_sha,
        event_payload_object_path(
            json.loads(
                port.read_file(
                    appended.commit_sha,
                    event_record_path(appended.event_sha256),
                )
            )["payload_sha256"]
        ),
    ) is not None


def test_v3_assignment_event_type_must_match_payload_state_in_auditor_and_taxonomy_preflight(
    monkeypatch,
) -> None:
    from sfra_memory import event_ledger as event_ledger_module
    from sfra_memory.event_ledger import (
        EventLedgerStreamAuditError,
        audit_event_ledger_stream,
        event_record_path,
    )
    from sfra_memory.event_ledger_v3_store import (
        _validate_non_taxonomy_event_payload_reference,
    )

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T02:05:00Z",
    )
    event_id = "store-v3-assignment-event-type-state-binding"
    appended = store.append_record_v3(
        **_v3_assignment_args(assignment, event_id)
    )

    event_raw = port.read_file(
        appended.commit_sha,
        event_record_path(appended.event_sha256),
    )
    assert event_raw is not None
    event = json.loads(event_raw)
    assert event["event_type"] == "facet_assignment_proposed"
    # This is a digest-valid EventRecord shape with a semantically mismatched
    # event classification. Exercise the replay helper directly, then inject
    # the same mismatch after immutable EventRecord parsing for the public
    # Auditor path without rewriting the synthetic B+ roots.
    mismatched_event = dict(event)
    mismatched_event["event_type"] = "facet_assignment_reviewed"

    taxonomy_raw = port.read_file(
        appended.commit_sha,
        "memory/v1/taxonomy/core-v1.json",
    )
    assert taxonomy_raw is not None
    with pytest.raises(
        MemoryStoreError,
        match="facet-assignment event type does not match its assignment state",
    ):
        _validate_non_taxonomy_event_payload_reference(
            store,
            appended.commit_sha,
            mismatched_event,
            timeline_taxonomy=json.loads(taxonomy_raw),
            timeline_taxonomy_digest=taxonomy_sha,
            payload_index=None,
            max_manifest_part_references=100_000,
        )

    original_validate_event = event_ledger_module._validated_event_record

    def return_mismatched_event(raw: bytes):
        parsed = original_validate_event(raw)
        if parsed.get("event_id") == event_id:
            parsed = dict(parsed)
            parsed["event_type"] = "facet_assignment_reviewed"
        return parsed

    monkeypatch.setattr(
        event_ledger_module,
        "_validated_event_record",
        return_mismatched_event,
    )
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="facet-assignment event type does not match its assignment state",
    ):
        audit_event_ledger_stream(
            port,
            appended.commit_sha,
            page_size=1,
        )

def test_v3_taxonomy_proposal_replays_cardinality_one_assignment_lineage(monkeypatch) -> None:
    from sfra_memory import (
        event_ledger as event_ledger_module,
        event_ledger_v3_store as v3_store_module,
        store as store_module,
    )
    from sfra_memory.event_ledger import (
        EventLedgerStreamAuditError,
        audit_event_ledger_stream,
    )

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    first = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-13T02:00:00Z",
    )
    store.append_record_v3(
        **_v3_assignment_args(first, "store-v3-cardinality-preflight-first")
    )

    # Simulate a structurally valid but semantically corrupt exact snapshot:
    # the candidate writer normally rejects this second, different active
    # value. Bypass only that append-time guard so both the EventLedger and
    # companion lineage roots remain well-formed and the public Auditor can
    # demonstrate the semantic failure independently.
    monkeypatch.setattr(
        store_module,
        "validate_cardinality_one_assignment",
        lambda *_args, **_kwargs: None,
    )
    # A successor proposal also checks that an active predecessor keeps the
    # same value. Bypass that append-time transition guard too, so this test
    # can exercise the independent taxonomy-preflight replay against a
    # structurally valid but semantically corrupted immutable history.
    monkeypatch.setattr(
        store_module,
        "validate_assignment_reopen_transition",
        lambda *_args, **_kwargs: None,
    )
    second = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.two",
        created_at="2026-12-13T02:01:00Z",
        supersedes=first["assignment_id"],
    )
    second_result = store.append_record_v3(
        **_v3_assignment_args(second, "store-v3-cardinality-preflight-second")
    )

    auditor_index_versions: list[int] = []
    original_auditor_index_builder = event_ledger_module._build_taxonomy_facet_index

    def counted_auditor_index_builder(taxonomy):
        auditor_index_versions.append(taxonomy.get("version"))
        return original_auditor_index_builder(taxonomy)

    monkeypatch.setattr(
        event_ledger_module,
        "_build_taxonomy_facet_index",
        counted_auditor_index_builder,
    )
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="successor proposal cannot change an active cardinality-one value during an overlapping validity window",
    ):
        audit_event_ledger_stream(port, second_result.commit_sha)
    assert auditor_index_versions == [1]

    before_head = port.head
    before_commits = port.commits
    proposal = json.loads(
        port.read_file(before_head, "memory/v1/taxonomy/core-v1.json")
    )
    proposal.update({
        "version": 2,
        "status": "review",
        "created_at": "2026-12-13T02:02:00Z",
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": taxonomy_sha,
        },
        "description": "Synthetic proposal must reject invalid assignment history.",
        "review": None,
    })

    preflight_index_versions: list[int] = []
    original_preflight_index_builder = v3_store_module._build_taxonomy_facet_index

    def counted_preflight_index_builder(taxonomy):
        preflight_index_versions.append(taxonomy.get("version"))
        return original_preflight_index_builder(taxonomy)

    monkeypatch.setattr(
        v3_store_module,
        "_build_taxonomy_facet_index",
        counted_preflight_index_builder,
    )
    with pytest.raises(
        MemoryStoreError,
        match="candidate facet-assignment lineage replay failed: successor proposal cannot change an active cardinality-one value during an overlapping validity window",
    ):
        store.propose_taxonomy_v3(
            proposal,
            event_id="store-v3-cardinality-preflight-proposal",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at="2026-12-13T02:02:00Z",
        )
    assert preflight_index_versions == [1]

    assert port.head == before_head
    assert port.commits == before_commits
def test_v3_taxonomy_replay_rejects_missing_reviewed_successor_lineage(monkeypatch) -> None:
    from sfra_memory.event_ledger_v3_store import (
        _preflight_taxonomy_snapshot_event_references,
    )

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T00:02:00Z",
    )
    store.append_record_v3(
        **_v3_assignment_args(proposal, "taxonomy-lineage-review-proposal")
    )

    review_time = "2026-12-13T00:03:00Z"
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
        **_v3_assignment_args(
            review,
            "taxonomy-lineage-review-decision",
            actor_type="user",
            actor_id="owner",
        )
    )

    catalogue_bytes = port.read_file(
        reviewed.commit_sha,
        "memory/v1/catalogue/current.json",
    )
    assert catalogue_bytes is not None
    writer = _load_v3_writer(
        store,
        reviewed.commit_sha,
        json.loads(catalogue_bytes),
    )
    assert _preflight_taxonomy_snapshot_event_references(
        store,
        reviewed.commit_sha,
        writer,
    )[3] == taxonomy_sha

    original = FacetAssignmentLineageIndex.get_reviewed_successor_reference

    def missing_successor(self, predecessor_assignment_id):
        assert original(self, predecessor_assignment_id) is not None
        return None

    monkeypatch.setattr(
        FacetAssignmentLineageIndex,
        "get_reviewed_successor_reference",
        missing_successor,
    )
    with pytest.raises(
        MemoryStoreError,
        match="facet assignment is not the exact unique successor indexed for its predecessor",
    ):
        _preflight_taxonomy_snapshot_event_references(
            store,
            reviewed.commit_sha,
            writer,
        )


def test_taxonomy_replay_requires_cardinality_one_representative(monkeypatch) -> None:
    from sfra_memory.event_ledger_v3_store import (
        _preflight_taxonomy_snapshot_event_references,
    )

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    snapshot = port.snapshots[port.head]
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(snapshot[taxonomy_path])
    facet = next(
        item for item in taxonomy["facets"]
        if item.get("facet_id") == "artifact.kind"
    )
    facet["cardinality"] = "one"
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)
    snapshot[taxonomy_path] = taxonomy_bytes
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(snapshot[catalogue_path])
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    snapshot[catalogue_path] = canonical_json_bytes(catalogue)

    store = MemoryStore(port)
    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T00:02:00Z",
    )
    appended = store.append_record_v3(
        **_v3_assignment_args(assignment, "taxonomy-lineage-cardinality-proposal")
    )
    catalogue_bytes = port.read_file(
        appended.commit_sha,
        "memory/v1/catalogue/current.json",
    )
    assert catalogue_bytes is not None
    writer = _load_v3_writer(
        store,
        appended.commit_sha,
        json.loads(catalogue_bytes),
    )
    assert _preflight_taxonomy_snapshot_event_references(
        store,
        appended.commit_sha,
        writer,
    )[3] == taxonomy_sha

    # A complete exact sidecar must first replay successfully.
    assert _preflight_taxonomy_snapshot_event_references(
        store,
        appended.commit_sha,
        writer,
    )[3] == taxonomy_sha

    monkeypatch.setattr(
        FacetAssignmentLineageIndex,
        "get_cardinality_representative",
        lambda self, group_key: None,
    )
    with pytest.raises(
        MemoryStoreError,
        match="candidate cardinality root does not point to the first or latest lineage reference",
    ):
        _preflight_taxonomy_snapshot_event_references(
            store,
            appended.commit_sha,
            writer,
        )


def test_v3_store_activates_exact_review_snapshot_atomically_and_replays_idempotently() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream, event_record_path

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal_time = "2026-12-13T01:10:00Z"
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
        "description": "Synthetic V3 taxonomy proposal for exact activation.",
        "review": None,
    })
    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-activation-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )

    reviewed_at = "2026-12-13T01:11:00Z"
    activated = store.activate_taxonomy_v3(
        taxonomy_id="sfra.core",
        version=2,
        reviewer="synthetic-reviewer",
        reviewed_at=reviewed_at,
        event_id="store-v3-taxonomy-activation",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=reviewed_at,
    )

    assert activated.idempotent_replay is False
    assert activated.sequence == proposed.sequence + 1
    assert activated.commit_sha == port.head
    active = dict(proposal)
    active.update({
        "status": "active",
        "review": {
            "reviewer": "synthetic-reviewer",
            "reviewed_at": reviewed_at,
            "outcome": "approved",
        },
    })
    active_bytes = canonical_json_bytes(active)
    active_digest = content_digest(active_bytes)
    assert activated.object_sha256 == active_digest
    assert activated.object_path == (
        "memory/v1/taxonomy/sfra.core-v2-active-"
        f"{active_digest.split(':', 1)[1]}.json"
    )
    assert port.read_file(activated.commit_sha, activated.object_path) == active_bytes
    assert port.read_file(
        activated.commit_sha,
        event_payload_object_path(active_digest),
    ) == active_bytes

    event_bytes = port.read_file(
        activated.commit_sha,
        event_record_path(activated.event_sha256),
    )
    event = json.loads(event_bytes)
    assert event["event_type"] == "facet_taxonomy_activated"
    assert event["created_at"] == reviewed_at
    assert event["actor"] == {
        "actor_type": "user",
        "actor_id": "synthetic-reviewer",
    }
    assert event["target"] == {
        "target_type": "facet_taxonomy",
        "target_id": "sfra.core@v2",
    }
    assert event["payload_sha256"] == active_digest
    assert event["metadata"] == {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "active",
        "taxonomy_path": activated.object_path,
        "reviewer": "synthetic-reviewer",
        "reviewed_at": reviewed_at,
    }

    catalogue = json.loads(
        port.read_file(activated.commit_sha, "memory/v1/catalogue/current.json")
    )
    assert catalogue["taxonomy"] == {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "path": activated.object_path,
        "sha256": active_digest,
        "status": "active",
    }
    event_head = json.loads(
        port.read_file(activated.commit_sha, EVENT_LEDGER_HEAD_PATH)
    )
    lineage_head = json.loads(
        port.read_file(activated.commit_sha, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
    )
    assert event_head["event_count"] == activated.sequence
    assert lineage_head["event_count"] == activated.sequence
    assert lineage_head["event_ledger_root_sha256"] == event_head["root_sha256"]

    audit = audit_event_ledger_stream(
        port,
        activated.commit_sha,
        page_size=1,
        scan_orphan_taxonomy_snapshots=True,
    )
    assert audit.event_count == activated.sequence

    # A replay of this activation remains idempotent even after a later
    # taxonomy version has become the current review snapshot. It must not
    # roll the catalogue pointer back to the historical active version.
    next_proposal_time = "2026-12-13T01:12:00Z"
    next_proposal = dict(active)
    next_proposal.update({
        "version": 3,
        "status": "review",
        "created_at": next_proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 2,
            "sha256": active_digest,
        },
        "description": "Synthetic next taxonomy proposal after v2 activation.",
        "review": None,
    })
    latest_proposal = store.propose_taxonomy_v3(
        next_proposal,
        event_id="store-v3-taxonomy-activation-followed-by-v3-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=next_proposal_time,
    )
    latest_catalogue_before_replay = json.loads(
        port.read_file(
            latest_proposal.commit_sha,
            "memory/v1/catalogue/current.json",
        )
    )
    assert latest_catalogue_before_replay["taxonomy"]["version"] == 3
    assert latest_catalogue_before_replay["taxonomy"]["status"] == "review"

    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    replay = store.activate_taxonomy_v3(
        taxonomy_id="sfra.core",
        version=2,
        reviewer="synthetic-reviewer",
        reviewed_at=reviewed_at,
        event_id="store-v3-taxonomy-activation",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=reviewed_at,
    )
    assert replay.idempotent_replay is True
    assert replay.commit_sha == latest_proposal.commit_sha
    assert replay.event_sha256 == activated.event_sha256
    assert replay.object_sha256 == active_digest
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


def test_taxonomy_activation_review_timestamp_must_not_predate_proposal_and_compares_instants() -> None:
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_taxonomy_activation_preserves_review_snapshot,
    )

    reviewed = {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "review",
        "created_at": "2026-12-13T01:00:00+02:00",
        "review": None,
        "facets": [],
    }
    active = dict(reviewed)
    active["status"] = "active"
    active["review"] = {
        "reviewer": "synthetic-reviewer",
        # Same instant as the proposal timestamp, expressed in UTC.
        "reviewed_at": "2026-12-12T23:00:00Z",
        "outcome": "approved",
    }

    validate_taxonomy_activation_preserves_review_snapshot(reviewed, active)

    active["review"] = {
        **active["review"],
        "reviewed_at": "2026-12-12T22:59:59Z",
    }
    with pytest.raises(
        FacetValidationError,
        match="review decision predates the exact reviewed snapshot",
    ):
        validate_taxonomy_activation_preserves_review_snapshot(reviewed, active)


def test_v3_taxonomy_activation_rejects_noncurrent_or_mismatched_review_without_commit() -> None:
    from sfra_memory.store import IdempotencyConflict

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal_time = "2026-12-13T01:20:00Z"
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
        "description": "Synthetic V3 taxonomy activation preflight.",
        "review": None,
    })
    store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-activation-preflight-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )

    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(ValueError, match="reviewer must match the authenticated actor"):
        store.activate_taxonomy_v3(
            taxonomy_id="sfra.core",
            version=2,
            reviewer="synthetic-reviewer",
            reviewed_at="2026-12-13T01:21:00Z",
            event_id="store-v3-taxonomy-activation-mismatch",
            actor_type="user",
            actor_id="different-actor",
            created_at="2026-12-13T01:21:00Z",
        )
    with pytest.raises(MemoryStoreError, match="only the exact current review taxonomy version"):
        store.activate_taxonomy_v3(
            taxonomy_id="sfra.core",
            version=3,
            reviewer="synthetic-reviewer",
            reviewed_at="2026-12-13T01:21:00Z",
            event_id="store-v3-taxonomy-activation-wrong-version",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at="2026-12-13T01:21:00Z",
        )
    with pytest.raises(ValueError, match="review timestamp must equal the activation event timestamp"):
        store.activate_taxonomy_v3(
            taxonomy_id="sfra.core",
            version=2,
            reviewer="synthetic-reviewer",
            reviewed_at="2026-12-13T01:21:00Z",
            event_id="store-v3-taxonomy-activation-mismatched-time",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at="2026-12-13T01:22:00Z",
        )
    with pytest.raises(
        MemoryStoreError,
        match="taxonomy activation changed the exact reviewed taxonomy",
    ):
        store.activate_taxonomy_v3(
            taxonomy_id="sfra.core",
            version=2,
            reviewer="synthetic-reviewer",
            reviewed_at="2026-12-13T01:19:00Z",
            event_id="store-v3-taxonomy-activation-before-proposal",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at="2026-12-13T01:19:00Z",
        )
    with pytest.raises(ValueError, match="requires an identified human reviewer"):
        store.activate_taxonomy_v3(
            taxonomy_id="sfra.core",
            version=2,
            reviewer="synthetic-reviewer",
            reviewed_at="2026-12-13T01:21:00Z",
            event_id="store-v3-taxonomy-activation-nonhuman-actor",
            actor_type="assistant",
            actor_id="synthetic-reviewer",
            created_at="2026-12-13T01:21:00Z",
        )
    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots

    activated_at = "2026-12-13T01:21:00Z"
    store.activate_taxonomy_v3(
        taxonomy_id="sfra.core",
        version=2,
        reviewer="synthetic-reviewer",
        reviewed_at=activated_at,
        event_id="store-v3-taxonomy-activation-idempotency",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=activated_at,
    )
    with pytest.raises(IdempotencyConflict, match="different transition"):
        store.activate_taxonomy_v3(
            taxonomy_id="sfra.core",
            version=2,
            reviewer="different-reviewer",
            reviewed_at=activated_at,
            event_id="store-v3-taxonomy-activation-idempotency",
            actor_type="user",
            actor_id="different-reviewer",
            created_at=activated_at,
        )


def test_v3_taxonomy_activation_rejects_review_history_that_cannot_fit_auditor_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import event_ledger_v3_store as v3_module

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal_time = "2026-12-13T01:30:00Z"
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
        "description": "Synthetic V3 taxonomy capacity preflight.",
        "review": None,
    })
    store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-activation-capacity-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )
    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    monkeypatch.setattr(v3_module, "MAX_TAXONOMY_SNAPSHOTS", 2)
    with pytest.raises(
        MemoryStoreError,
        match="candidate taxonomy history has reached the 1,000 snapshot Auditor limit",
    ):
        store.activate_taxonomy_v3(
            taxonomy_id="sfra.core",
            version=2,
            reviewer="synthetic-reviewer",
            reviewed_at="2026-12-13T01:31:00Z",
            event_id="store-v3-taxonomy-activation-capacity",
            actor_type="user",
            actor_id="synthetic-reviewer",
            created_at="2026-12-13T01:31:00Z",
        )
    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


def test_v3_taxonomy_activation_replans_after_competing_event_append() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal_time = "2026-12-13T01:40:00Z"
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
        "description": "Synthetic V3 taxonomy proposal before concurrent activation.",
        "review": None,
    })
    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-activation-race-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )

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
            race["interaction_result"] = MemoryStore(port).append_record_v3(
                **_append_args(
                    "store-v3-taxonomy-activation-race-interaction",
                    sample_interaction("competing V3 append precedes taxonomy activation"),
                )
            )
        return original_commit_files(
            updates,
            expected_head=expected_head,
            message=message,
            branch=branch,
        )

    port.commit_files = competing_commit_files
    reviewed_at = "2026-12-13T01:41:00Z"
    activated = MemoryStore(port).activate_taxonomy_v3(
        taxonomy_id="sfra.core",
        version=2,
        reviewer="synthetic-reviewer",
        reviewed_at=reviewed_at,
        event_id="store-v3-taxonomy-activation-race",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=reviewed_at,
    )

    interaction = race["interaction_result"]
    assert interaction is not None
    assert interaction.sequence == proposed.sequence + 1
    assert activated.sequence == interaction.sequence + 1
    assert activated.commit_sha == port.head
    # Count all calls: stale activation, nested competing interaction, retried activation.
    assert race["commit_attempts"] == 3
    assert port.commits == 3
    assert port.force_used is False

    audited = audit_event_ledger_stream(
        port,
        activated.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == activated.sequence
    assert audited.orphan_event_record_count == 0
    assert audited.orphan_taxonomy_snapshot_count == 0
    assert audited.orphan_facet_assignment_reference_count == 0
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }
    assert audited.taxonomy_snapshots_verified == 3


def test_v3_store_activates_exact_review_snapshot_atomically_and_replays_on_descendant() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.event_ledger import event_record_path

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal_time = "2026-12-13T03:00:00Z"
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
        "description": "Candidate V3 taxonomy proposal before explicit activation.",
        "review": None,
    })
    proposed = store.propose_taxonomy_v3(
        proposal,
        event_id="store-v3-taxonomy-explicit-proposal",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=proposal_time,
    )
    review_bytes = port.read_file(proposed.commit_sha, proposed.object_path)
    assert review_bytes == canonical_json_bytes(proposal)

    reviewed_at = "2026-12-13T03:05:00Z"
    activation_args = {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "reviewer": "synthetic-reviewer",
        "reviewed_at": reviewed_at,
        "event_id": "store-v3-taxonomy-explicit-activation",
        "actor_type": "user",
        "actor_id": "synthetic-reviewer",
        "created_at": reviewed_at,
    }
    activated = store.activate_taxonomy_v3(**activation_args)
    assert activated.sequence == 2
    assert activated.idempotent_replay is False
    assert activated.commit_sha == port.head

    expected_active = dict(proposal)
    expected_active["status"] = "active"
    expected_active["review"] = {
        "reviewer": "synthetic-reviewer",
        "reviewed_at": reviewed_at,
        "outcome": "approved",
    }
    active_bytes = canonical_json_bytes(expected_active)
    assert port.read_file(activated.commit_sha, activated.object_path) == active_bytes
    assert content_digest(active_bytes) == activated.object_sha256

    event = json.loads(
        port.read_file(
            activated.commit_sha,
            event_record_path(activated.event_sha256),
        )
    )
    assert event["event_type"] == "facet_taxonomy_activated"
    assert event["actor"] == {
        "actor_type": "user",
        "actor_id": "synthetic-reviewer",
    }
    assert event["target"] == {
        "target_type": "facet_taxonomy",
        "target_id": "sfra.core@v2",
    }
    assert event["payload_sha256"] == activated.object_sha256
    assert event["metadata"] == {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "active",
        "taxonomy_path": activated.object_path,
        "reviewer": "synthetic-reviewer",
        "reviewed_at": reviewed_at,
    }

    catalogue = json.loads(
        port.read_file(activated.commit_sha, "memory/v1/catalogue/current.json")
    )
    assert catalogue["taxonomy"] == {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "path": activated.object_path,
        "sha256": activated.object_sha256,
        "status": "active",
    }
    sidecar = json.loads(
        port.read_file(activated.commit_sha, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
    )
    event_head = json.loads(
        port.read_file(activated.commit_sha, EVENT_LEDGER_HEAD_PATH)
    )
    assert sidecar["event_count"] == 2
    assert sidecar["assignment_event_count"] == 0
    assert sidecar["event_ledger_root_sha256"] == event_head["root_sha256"]

    snapshot_count_after_activation = len(port.snapshots)
    first_replay = store.activate_taxonomy_v3(**activation_args)
    assert first_replay.idempotent_replay is True
    assert first_replay.commit_sha == activated.commit_sha
    assert first_replay.event_sha256 == activated.event_sha256
    assert len(port.snapshots) == snapshot_count_after_activation

    # A descendant may already contain a later proposal. Replaying the earlier
    # approval must still resolve by its immutable EventRecord, not by requiring
    # the current catalogue pointer to remain on version 2.
    next_time = "2026-12-13T03:10:00Z"
    next_proposal = dict(expected_active)
    next_proposal.update({
        "version": 3,
        "status": "review",
        "created_at": next_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 2,
            "sha256": activated.object_sha256,
        },
        "description": "Next candidate taxonomy proposal after version 2 activation.",
        "review": None,
    })
    proposed_v3 = store.propose_taxonomy_v3(
        next_proposal,
        event_id="store-v3-taxonomy-explicit-proposal-v3",
        actor_type="user",
        actor_id="synthetic-reviewer",
        created_at=next_time,
    )
    commits_before_descendant_replay = port.commits
    descendant_replay = store.activate_taxonomy_v3(**activation_args)
    assert descendant_replay.idempotent_replay is True
    assert descendant_replay.commit_sha == proposed_v3.commit_sha
    assert descendant_replay.event_sha256 == activated.event_sha256
    assert port.commits == commits_before_descendant_replay

    audited = audit_event_ledger_stream(
        port,
        proposed_v3.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 3
    assert audited.taxonomy_snapshots_verified == 4
    assert audited.taxonomy_snapshot_file_count == 4
    assert audited.orphan_taxonomy_snapshot_count == 0
    assert audited.orphan_event_record_count == 0


@pytest.mark.parametrize(
    ("timestamp_field", "invalid_value"),
    [
        pytest.param("created_at", "2026-12-13T01:00:00", id="proposal-time-naive"),
        pytest.param("reviewed_at", "2026-12-13T01:01:00", id="review-time-naive"),
        pytest.param("created_at", "not-an-iso-timestamp", id="proposal-time-malformed"),
        pytest.param("reviewed_at", "not-an-iso-timestamp", id="review-time-malformed"),
        pytest.param("created_at", None, id="proposal-time-missing"),
        pytest.param("reviewed_at", None, id="review-time-missing"),
    ],
)


def test_taxonomy_activation_rejects_naive_or_malformed_timestamps(
    timestamp_field: str,
    invalid_value: object,
) -> None:
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_taxonomy_activation_preserves_review_snapshot,
    )

    reviewed = {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "review",
        "created_at": "2026-12-13T01:00:00Z",
        "review": None,
        "facets": [],
    }
    active = dict(reviewed)
    active["status"] = "active"
    active["review"] = {
        "reviewer": "synthetic-reviewer",
        "reviewed_at": "2026-12-13T01:01:00Z",
        "outcome": "approved",
    }

    if timestamp_field == "created_at":
        reviewed["created_at"] = invalid_value
        active["created_at"] = invalid_value
    else:
        active["review"]["reviewed_at"] = invalid_value

    with pytest.raises(
        FacetValidationError,
        match="taxonomy activation timestamps must be valid timezone-aware ISO-8601 values",
    ):
        validate_taxonomy_activation_preserves_review_snapshot(reviewed, active)


def test_taxonomy_replay_rejects_missing_reviewed_successor_lineage(monkeypatch) -> None:
    from sfra_memory.event_ledger_v3_store import (
        _preflight_taxonomy_snapshot_event_references,
    )

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    proposal = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T00:02:00Z",
    )
    proposed = store.append_record_v3(
        **_v3_assignment_args(proposal, "taxonomy-lineage-review-proposal")
    )

    review_time = "2026-12-13T00:03:00Z"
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
        **_v3_assignment_args(
            review,
            "taxonomy-lineage-review-decision",
            actor_type="user",
            actor_id="owner",
        )
    )

    catalogue_bytes = port.read_file(
        reviewed.commit_sha,
        "memory/v1/catalogue/current.json",
    )
    assert catalogue_bytes is not None
    writer = _load_v3_writer(
        store,
        reviewed.commit_sha,
        json.loads(catalogue_bytes),
    )
    replayed = _preflight_taxonomy_snapshot_event_references(
        store,
        reviewed.commit_sha,
        writer,
    )
    assert replayed[3] == taxonomy_sha

    original = FacetAssignmentLineageIndex.get_reviewed_successor_reference

    def missing_successor(self, predecessor_assignment_id):
        # Preserve the exact pinned sidecar object while modelling one damaged
        # reviewed-successor lookup, the relation the public Auditor requires.
        original(self, predecessor_assignment_id)
        return None

    monkeypatch.setattr(
        FacetAssignmentLineageIndex,
        "get_reviewed_successor_reference",
        missing_successor,
    )
    with pytest.raises(
        MemoryStoreError,
        match="facet assignment is not the exact unique successor indexed for its predecessor",
    ):
        _preflight_taxonomy_snapshot_event_references(
            store,
            reviewed.commit_sha,
            writer,
        )


@pytest.mark.parametrize("digest_case", ["missing", "null", "mismatched"])
def test_v3_store_rejects_assignment_without_exact_current_taxonomy_digest(
    digest_case: str,
) -> None:
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T05:00:00Z",
    )
    if digest_case == "missing":
        assignment["taxonomy"].pop("taxonomy_sha256")
    elif digest_case == "null":
        assignment["taxonomy"]["taxonomy_sha256"] = None
    else:
        assignment["taxonomy"]["taxonomy_sha256"] = "sha256:" + ("f" * 64)
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")

    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    with pytest.raises(
        MemorySchemaError,
        match="candidate facet assignment failed taxonomy, cardinality or review validation",
    ):
        store.append_record_v3(
            **_v3_assignment_args(
                assignment,
                f"store-v3-reject-taxonomy-digest-{digest_case}",
            )
        )

    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots




def test_v3_reader_rejects_unverified_supersession_before_facet_suppression(
    monkeypatch,
) -> None:
    from sfra_memory.reader import MemoryReadError, MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    source_commit = "a" * 40
    artifact_created_at = "2026-12-13T03:10:00Z"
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
    artifact_payload = b"synthetic assignment target for unverified successor"
    appended_artifact = store.append_artifact_payload_v3(
        artifact,
        artifact_payload,
        event_id="store-v3-reader-unverified-successor-artifact",
        actor_type="system",
        actor_id="synthetic-reader-test",
        created_at=artifact_created_at,
    )
    persisted_artifact = json.loads(
        port.snapshots[appended_artifact.commit_sha][appended_artifact.object_path]
    )

    proposal = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-13T03:11:00Z",
    )
    proposal["target"].update({
        "target_id": appended_artifact.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": source_commit,
    })
    proposal["assignment_id"] = logical_record_id(proposal, "assignment_id")
    appended_proposal = store.append_record_v3(
        **_v3_assignment_args(
            proposal,
            "store-v3-reader-unverified-successor-proposal",
        )
    )

    valid_result = MemoryReader(port).query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_proposal.commit_sha,
    )
    assert valid_result["total_matches"] == 1
    assert valid_result["results"][0]["object_sha256"] == appended_artifact.object_sha256

    # Bypass only the Store's semantic transition guard to synthesize a
    # schema-valid but historically unauthenticated successor. Canonical
    # objects, EventRecord classification and lineage indexes remain real.
    monkeypatch.setattr(
        store,
        "_validate_candidate_facet_assignment_append",
        lambda *_args, **_kwargs: True,
    )
    review_time = "2026-12-13T03:12:00Z"
    invalid_successor = dict(proposal)
    invalid_successor.update({
        "state": "superseded",
        "origin": "reviewer",
        "created_at": review_time,
        "supersedes": proposal["assignment_id"],
        "review": {
            "reviewer": "synthetic-owner",
            "reviewed_at": review_time,
            "outcome": "rejected",
        },
    })
    invalid_successor["assignment_id"] = logical_record_id(
        invalid_successor,
        "assignment_id",
    )
    corrupted = store.append_record_v3(
        **_v3_assignment_args(
            invalid_successor,
            "store-v3-reader-unverified-successor-supersession",
            actor_type="user",
            actor_id="different-owner",
        )
    )
    assert corrupted.sequence == appended_proposal.sequence + 1
    assert corrupted.commit_sha == port.head

    # The Reader must fail closed before an unverified supersedes edge can
    # suppress the original assignment from the public facet query.
    with pytest.raises(
        MemoryReadError,
        match="candidate facet-assignment successor lacks valid provenance or transition semantics",
    ):
        MemoryReader(port).query_memory_records(
            [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
            states=("confirmed",),
            families=("artifacts",),
            limit=10,
            commit_sha=corrupted.commit_sha,
        )




def test_v3_store_requires_owner_review_for_supersession_and_allows_reopen() -> None:
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    proposal = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-09T10:15:00Z",
    )
    proposed = store.append_record_v3(
        **_v3_assignment_args(proposal, "store-v3-superseded-proposal")
    )
    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)

    unreviewed = dict(proposal)
    unreviewed.update({
        "state": "superseded",
        "origin": "model",
        "created_at": "2026-12-09T10:16:00Z",
        "supersedes": proposal["assignment_id"],
        "review": None,
    })
    unreviewed["assignment_id"] = logical_record_id(unreviewed, "assignment_id")
    with pytest.raises(MemorySchemaError, match="candidate facet assignment failed"):
        store.append_record_v3(
            **_v3_assignment_args(
                unreviewed,
                "store-v3-superseded-without-owner-review",
                actor_type="system",
                actor_id="synthetic-system",
            )
        )
    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots

    reviewed_at = "2026-12-09T10:17:00Z"
    superseded = dict(proposal)
    superseded.update({
        "state": "superseded",
        "origin": "reviewer",
        "created_at": reviewed_at,
        "supersedes": proposal["assignment_id"],
        "review": {
            "reviewer": "synthetic-owner",
            "reviewed_at": reviewed_at,
            "outcome": "rejected",
        },
    })
    superseded["assignment_id"] = logical_record_id(superseded, "assignment_id")
    retired = store.append_record_v3(
        **_v3_assignment_args(
            superseded,
            "store-v3-superseded-owner-review",
            actor_type="user",
            actor_id="synthetic-owner",
        )
    )
    assert retired.sequence == 2

    reopened = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.two",
        state="proposed",
        origin="model",
        created_at="2026-12-09T10:18:00Z",
        supersedes=superseded["assignment_id"],
    )
    next_proposal = store.append_record_v3(
        **_v3_assignment_args(
            reopened,
            "store-v3-superseded-reopen",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )
    assert next_proposal.sequence == 3
    assert port.head == next_proposal.commit_sha




def test_v3_superseded_assignment_releases_cardinality_slot_and_preserves_auditable_chain() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.facet_assignment_lineage import (
        cardinality_group_key_for_assignment,
    )

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    first = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-13T02:00:00Z",
    )
    first_result = store.append_record_v3(
        **_v3_assignment_args(first, "store-v3-superseded-first-proposal")
    )

    same_value_successor = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        origin="rule",
        created_at="2026-12-13T02:01:00Z",
        supersedes=first["assignment_id"],
    )
    second_result = store.append_record_v3(
        **_v3_assignment_args(
            same_value_successor,
            "store-v3-superseded-same-value-successor",
            actor_type="system",
            actor_id="synthetic-rule-engine",
        )
    )

    supersession_time = "2026-12-13T02:02:00Z"
    superseded = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="superseded",
        origin="reviewer",
        value="artifact.kind.one",
        created_at=supersession_time,
        supersedes=same_value_successor["assignment_id"],
        review={
            "reviewer": "synthetic-owner",
            "reviewed_at": supersession_time,
            "outcome": "rejected",
        },
    )
    superseded_result = store.append_record_v3(
        **_v3_assignment_args(
            superseded,
            "store-v3-superseded-owner-marker",
            actor_type="user",
            actor_id="synthetic-owner",
        )
    )

    reopened_time = "2026-12-13T02:03:00Z"
    reopened = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="proposed",
        origin="model",
        value="artifact.kind.two",
        created_at=reopened_time,
        supersedes=superseded["assignment_id"],
    )
    reopened_result = store.append_record_v3(
        **_v3_assignment_args(
            reopened,
            "store-v3-superseded-reopen-with-new-value",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )

    assert [
        first_result.sequence,
        second_result.sequence,
        superseded_result.sequence,
        reopened_result.sequence,
    ] == [1, 2, 3, 4]
    assert all(
        result.idempotent_replay is False
        for result in (
            first_result,
            second_result,
            superseded_result,
            reopened_result,
        )
    )

    sidecar = json.loads(
        port.read_file(
            reopened_result.commit_sha,
            FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
        )
    )
    lineage_root = port.read_file(
        reopened_result.commit_sha,
        sidecar["lineage_root_path"],
    )
    lineage = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        reopened_result.commit_sha,
        lineage_root,
    )
    assert lineage.assignment_event_count == 4
    assert lineage.assignment_id_count == 4
    assert lineage.successor_edge_count == 3
    assert lineage.reviewed_successor_count == 1
    assert lineage.cardinality_group_count == 1

    group_key = cardinality_group_key_for_assignment(first, cardinality_one=True)
    assert group_key is not None
    # New writes keep the cardinality root on the latest transition so
    # append validation stays O(log N); the Auditor still verifies the full
    # first-to-latest successor chain in event order.
    representative = lineage.get_cardinality_representative(group_key)
    assert representative is not None
    assert representative.sequence == reopened_result.sequence
    assert representative.assignment_sha256 == reopened_result.object_sha256

    expected_edges = (
        (first, second_result),
        (same_value_successor, superseded_result),
        (superseded, reopened_result),
    )
    for predecessor, successor_result in expected_edges:
        reference = lineage.get_reviewed_successor_reference(
            predecessor["assignment_id"]
        )
        assert reference is not None
        assert reference.sequence == successor_result.sequence
        assert reference.assignment_sha256 == successor_result.object_sha256

    audit = audit_event_ledger_stream(
        port,
        reopened_result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audit.complete is True
    assert audit.event_count == audit.verified_event_count == 4
    assert audit.facet_assignment_events_verified == 4
    assert audit.facet_assignment_reviews_verified == 1
    assert audit.orphan_facet_assignment_reference_count == 0

    # The public Reader must apply the same terminal-slot semantics as Store
    # and Auditor: consumed historical values no longer occupy cardinality one.
    from sfra_memory.facet_engine import filter_candidates_by_facets
    from sfra_memory.reader import MemoryReader

    reader = MemoryReader(port)
    reader_head, reader_catalogue = reader._snapshot(
        reopened_result.commit_sha,
        allow_v2=True,
    )
    reader_taxonomy = reader._load_current_taxonomy(reader_head, reader_catalogue)
    reader_assignments = reader._candidate_v2_facet_assignments(
        reader_head,
        reader_catalogue,
        reader_taxonomy,
    )
    reader_candidate = {
        "facet_assignments": [assignment for _digest, assignment in reader_assignments]
    }
    assert len(reader_assignments) == 4  # full immutable assignment history remains loaded
    verified_successors = reader._validated_assignment_successor_ids[reader_head]
    assert len(verified_successors) == 3
    assert filter_candidates_by_facets(
        [reader_candidate],
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        taxonomy=reader_taxonomy,
        validated_successor_assignment_ids=verified_successors,
    ) == []
    assert filter_candidates_by_facets(
        [reader_candidate],
        [{"facet_id": "artifact.kind", "value": "artifact.kind.two"}],
        states=("proposed",),
        taxonomy=reader_taxonomy,
        validated_successor_assignment_ids=verified_successors,
    ) == [reader_candidate]

    # Replays of every historical node remain idempotent after the chain has
    # advanced. In particular, cardinality validation must use each replay's
    # original EventLedger sequence, not the current HEAD sequence.
    replay_head = port.head
    replay_cases = (
        (
            first,
            "store-v3-superseded-first-proposal",
            "assistant",
            "model",
        ),
        (
            same_value_successor,
            "store-v3-superseded-same-value-successor",
            "system",
            "synthetic-rule-engine",
        ),
        (
            superseded,
            "store-v3-superseded-owner-marker",
            "user",
            "synthetic-owner",
        ),
        (
            reopened,
            "store-v3-superseded-reopen-with-new-value",
            "assistant",
            "synthetic-model",
        ),
    )
    for record, event_id, actor_type, actor_id in replay_cases:
        replayed = store.append_record_v3(
            **_v3_assignment_args(
                record,
                event_id,
                actor_type=actor_type,
                actor_id=actor_id,
            )
        )
        assert replayed.idempotent_replay is True
        assert replayed.sequence == (
            1 if record is first
            else 2 if record is same_value_successor
            else 3 if record is superseded
            else 4
        )
        assert replayed.commit_sha == replay_head
    assert port.head == replay_head
    assert port.commits == 4

    # Taxonomy proposal performs a separate bounded EventLedger/lineage
    # preflight. It must replay this complete supersession/reopen history too.
    current_taxonomy = json.loads(
        port.read_file(
            replay_head,
            "memory/v1/taxonomy/core-v1.json",
        )
    )
    proposal_time = "2026-12-13T02:05:00Z"
    taxonomy_proposal = dict(current_taxonomy)
    taxonomy_proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": taxonomy_sha,
        },
        "description": "Synthetic taxonomy proposal after assignment supersession history.",
        "review": None,
    })
    taxonomy_result = store.propose_taxonomy_v3(
        taxonomy_proposal,
        event_id="store-v3-taxonomy-proposal-after-supersession-chain",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=proposal_time,
    )
    assert taxonomy_result.sequence == 5
    assert taxonomy_result.commit_sha == port.head

    taxonomy_audit = audit_event_ledger_stream(
        port,
        taxonomy_result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert taxonomy_audit.complete is True
    assert taxonomy_audit.event_count == taxonomy_audit.verified_event_count == 5
    assert taxonomy_audit.facet_assignment_events_verified == 4
    assert taxonomy_audit.facet_assignment_reviews_verified == 1
    assert taxonomy_audit.orphan_facet_assignment_reference_count == 0




def test_v3_store_allows_exact_historical_assignment_duplicate_after_successor() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    proposal = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-13T04:30:00Z",
    )
    first = store.append_record_v3(
        **_v3_assignment_args(
            proposal,
            "store-v3-historical-duplicate-root-original",
        )
    )

    review_time = "2026-12-13T04:31:00Z"
    rejected = dict(proposal)
    rejected.update({
        "state": "rejected",
        "origin": "reviewer",
        "created_at": review_time,
        "supersedes": proposal["assignment_id"],
        "review": {
            "reviewer": "synthetic-owner",
            "reviewed_at": review_time,
            "outcome": "rejected",
        },
    })
    rejected["assignment_id"] = logical_record_id(rejected, "assignment_id")
    reviewed = store.append_record_v3(
        **_v3_assignment_args(
            rejected,
            "store-v3-historical-duplicate-root-review",
            actor_type="user",
            actor_id="synthetic-owner",
        )
    )

    # A second event may reference the exact same reviewed successor object.
    # It is not a second transition and must keep the original predecessor
    # edge, cardinality leaf and owner-review counter unchanged.
    duplicate_reviewed = store.append_record_v3(
        **_v3_assignment_args(
            rejected,
            "store-v3-historical-duplicate-root-review-duplicate-event",
            actor_type="user",
            actor_id="synthetic-owner",
        )
    )
    assert duplicate_reviewed.sequence == 3
    assert duplicate_reviewed.idempotent_replay is False
    assert duplicate_reviewed.object_sha256 == reviewed.object_sha256

    # A distinct EventRecord may also reference the same immutable proposal
    # after that proposal already has a successor. It is historical, not a
    # new cardinality transition, and must not move the current group leaf.
    duplicate = store.append_record_v3(
        **_v3_assignment_args(
            proposal,
            "store-v3-historical-duplicate-root-later-event",
        )
    )
    assert [
        first.sequence,
        reviewed.sequence,
        duplicate_reviewed.sequence,
        duplicate.sequence,
    ] == [1, 2, 3, 4]
    assert duplicate.idempotent_replay is False
    assert duplicate.object_sha256 == first.object_sha256
    assert duplicate.commit_sha == port.head

    sidecar = json.loads(
        port.read_file(
            duplicate.commit_sha,
            FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
        )
    )
    lineage_root = port.read_file(
        duplicate.commit_sha,
        sidecar["lineage_root_path"],
    )
    lineage = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        duplicate.commit_sha,
        lineage_root,
    )
    assert lineage.assignment_event_count == 4
    assert lineage.assignment_id_count == 2
    assert lineage.reviewed_successor_count == 1
    assert lineage.successor_edge_count == 1
    assert lineage.get_reviewed_successor_reference(
        proposal["assignment_id"]
    ).sequence == reviewed.sequence
    assert lineage.cardinality_group_count == 1

    group_key = cardinality_group_key_for_assignment(proposal, cardinality_one=True)
    assert group_key is not None
    cardinality_root_reference = lineage.get_cardinality_representative(group_key)
    assert cardinality_root_reference is not None
    # Neither repeated EventRecord moves the root away from the rejection
    # that consumed the first proposal.
    assert cardinality_root_reference.sequence == reviewed.sequence
    assert cardinality_root_reference.assignment_sha256 == reviewed.object_sha256

    # A proposal may reopen the cardinality-one slot after the rejected
    # terminal state, using the true terminal predecessor even though later
    # EventRecords repeated both the proposal and its reviewed successor.
    reopened = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="proposed",
        origin="model",
        value="artifact.kind.two",
        created_at="2026-12-13T04:32:00Z",
        supersedes=rejected["assignment_id"],
    )
    reopened_result = store.append_record_v3(
        **_v3_assignment_args(
            reopened,
            "store-v3-historical-duplicate-root-reopen",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )
    assert reopened_result.sequence == 5
    assert reopened_result.commit_sha == port.head

    final_sidecar = json.loads(
        port.read_file(
            reopened_result.commit_sha,
            FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
        )
    )
    final_lineage_root = port.read_file(
        reopened_result.commit_sha,
        final_sidecar["lineage_root_path"],
    )
    final_lineage = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        reopened_result.commit_sha,
        final_lineage_root,
    )
    final_cardinality_leaf = final_lineage.get_cardinality_representative(group_key)
    assert final_lineage.assignment_event_count == 5
    assert final_lineage.assignment_id_count == 3
    assert final_lineage.successor_edge_count == 2
    # Proposal continuation is a lineage edge, not an owner review decision;
    # the duplicate reviewed EventRecord does not increment the review count.
    assert final_lineage.reviewed_successor_count == 1
    assert final_lineage.cardinality_group_count == 1
    assert final_cardinality_leaf is not None
    assert final_cardinality_leaf.sequence == reopened_result.sequence
    assert final_cardinality_leaf.assignment_sha256 == reopened_result.object_sha256
    audit = audit_event_ledger_stream(
        port,
        reopened_result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audit.complete is True
    assert audit.event_count == audit.verified_event_count == 5
    assert audit.facet_assignment_events_verified == 5
    assert audit.facet_assignment_reviews_verified == 1
    assert audit.orphan_facet_assignment_reference_count == 0



def test_v3_auditor_accepts_repeated_successor_event_without_duplicate_lineage_edge() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    proposal = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-13T04:40:00Z",
    )
    first = store.append_record_v3(
        **_v3_assignment_args(
            proposal,
            "store-v3-duplicate-successor-audit-proposal",
        )
    )

    review_time = "2026-12-13T04:41:00Z"
    rejected = dict(proposal)
    rejected.update({
        "state": "rejected",
        "origin": "reviewer",
        "created_at": review_time,
        "supersedes": proposal["assignment_id"],
        "review": {
            "reviewer": "synthetic-owner",
            "reviewed_at": review_time,
            "outcome": "rejected",
        },
    })
    rejected["assignment_id"] = logical_record_id(rejected, "assignment_id")
    first_successor = store.append_record_v3(
        **_v3_assignment_args(
            rejected,
            "store-v3-duplicate-successor-audit-first-review",
            actor_type="user",
            actor_id="synthetic-owner",
        )
    )
    duplicate_successor = store.append_record_v3(
        **_v3_assignment_args(
            rejected,
            "store-v3-duplicate-successor-audit-second-review-event",
            actor_type="user",
            actor_id="synthetic-owner",
        )
    )

    assert [first.sequence, first_successor.sequence, duplicate_successor.sequence] == [1, 2, 3]
    assert duplicate_successor.idempotent_replay is False
    assert duplicate_successor.object_sha256 == first_successor.object_sha256

    audit = audit_event_ledger_stream(
        port,
        duplicate_successor.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audit.complete is True
    assert audit.event_count == audit.verified_event_count == 3
    assert audit.facet_assignment_events_verified == 3
    assert audit.facet_assignment_reviews_verified == 1
    assert audit.orphan_facet_assignment_reference_count == 0




def test_authoritative_sfra_memory_assignment_schema_fixture_is_pinned_and_accepts_supersession() -> None:
    from pathlib import Path
    from jsonschema import Draft202012Validator, FormatChecker, ValidationError

    fixture = (
        Path(__file__).parent
        / "fixtures"
        / "sfra-memory-facet-assignment.schema.json"
    )
    raw = fixture.read_bytes()
    blob_header = b"blob " + str(len(raw)).encode("ascii") + bytes((0,))
    assert hashlib.sha1(blob_header + raw).hexdigest() == (
        "ae87cc0b7518110aa56b10f95cb3d251ed24adfa"
    )

    schema = json.loads(raw.decode("utf-8", errors="strict"))
    review_outcomes = schema["properties"]["review"]["properties"]["outcome"]["enum"]
    assert review_outcomes == ["confirmed", "rejected", "disputed"]
    validator = Draft202012Validator(schema, format_checker=FormatChecker())

    reviewed_at = "2026-12-13T03:00:00Z"
    superseded = make_candidate_assignment(
        state="superseded",
        origin="reviewer",
        created_at=reviewed_at,
        supersedes="sha256:" + "a" * 64,
        review={
            "reviewer": "synthetic-owner",
            "reviewed_at": reviewed_at,
            "outcome": "rejected",
        },
    )
    superseded["assignment_id"] = logical_record_id(superseded, "assignment_id")
    validator.validate(superseded)

    incompatible = dict(superseded)
    incompatible["review"] = dict(superseded["review"], outcome="superseded")
    with pytest.raises(ValidationError):
        validator.validate(incompatible)



def test_v3_cardinality_one_append_and_audit_object_reads_are_linear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import event_ledger as event_ledger_module
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    object_reads: list[str] = []
    original_read_file = port.read_file

    def counted_read_file(commit_sha: str, file_path: str):
        if file_path.startswith("memory/v1/objects/sha256/"):
            object_reads.append(file_path)
        return original_read_file(commit_sha, file_path)

    port.read_file = counted_read_file

    previous = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="proposed",
        origin="model",
        created_at="2026-12-13T04:40:00Z",
    )
    store.append_record_v3(
        **_v3_assignment_args(
            previous,
            "linear-cardinality-chain-000",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )

    transition_count = 24
    for sequence in range(1, transition_count + 1):
        origin = "rule" if sequence % 2 else "model"
        actor_type = "system" if origin == "rule" else "assistant"
        successor = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            state="proposed",
            origin=origin,
            created_at=f"2026-12-13T04:{40 + sequence // 60:02d}:{sequence % 60:02d}Z",
            supersedes=previous["assignment_id"],
        )
        store.append_record_v3(
            **_v3_assignment_args(
                successor,
                f"linear-cardinality-chain-{sequence:03d}",
                actor_type=actor_type,
                actor_id=f"synthetic-{origin}",
            )
        )
        previous = successor

    # Store append performs a constant number of predecessor object reads per
    # transition. A regression that restarts from the first representative
    # would grow quadratically across these 24 appends.
    append_object_reads = len(object_reads)
    assert append_object_reads <= 8 * transition_count + 12

    object_reads.clear()
    facet_index_versions: list[int] = []
    original_facet_index_builder = event_ledger_module._build_taxonomy_facet_index

    def counted_facet_index_builder(taxonomy):
        facet_index_versions.append(taxonomy.get("version"))
        return original_facet_index_builder(taxonomy)

    monkeypatch.setattr(
        event_ledger_module,
        "_build_taxonomy_facet_index",
        counted_facet_index_builder,
    )
    audit = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
    )
    assert audit.complete is True
    assert audit.event_count == audit.verified_event_count == transition_count + 1

    # The event-time taxonomy is immutable for this entire chain. Its facet ID
    # lookup must therefore be built once, not rescanned for every assignment.
    assert facet_index_versions == [1]

    # Auditor carries the current lineage reference per cardinality group and
    # must not re-read every historical assignment for every later event.
    audit_object_reads = len(object_reads)
    assert audit_object_reads <= 8 * (transition_count + 1) + 12




def test_v3_streaming_auditor_reads_cardinality_assignment_objects_linearly_across_pages(
    monkeypatch,
) -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    first = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-13T02:59:00Z",
    )
    first_result = store.append_record_v3(
        **_v3_assignment_args(first, "store-v3-linear-cardinality-first")
    )
    results = [first_result]
    current = first

    # Alternate owner supersession and model re-proposal so the same
    # cardinality-one group develops a long immutable successor chain.
    for cycle in range(1, 21):
        supersession_time = f"2026-12-13T03:{cycle:02d}:00Z"
        superseded = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            state="superseded",
            origin="reviewer",
            value=current["value"],
            created_at=supersession_time,
            supersedes=current["assignment_id"],
            review={
                "reviewer": "synthetic-owner",
                "reviewed_at": supersession_time,
                "outcome": "rejected",
            },
        )
        superseded_result = store.append_record_v3(
            **_v3_assignment_args(
                superseded,
                f"store-v3-linear-cardinality-superseded-{cycle}",
                actor_type="user",
                actor_id="synthetic-owner",
            )
        )
        results.append(superseded_result)

        reopen_time = f"2026-12-13T03:{cycle:02d}:30Z"
        next_value = (
            "artifact.kind.two"
            if current["value"] == "artifact.kind.one"
            else "artifact.kind.one"
        )
        reopened = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            state="proposed",
            origin="model",
            value=next_value,
            created_at=reopen_time,
            supersedes=superseded["assignment_id"],
        )
        reopened_result = store.append_record_v3(
            **_v3_assignment_args(
                reopened,
                f"store-v3-linear-cardinality-reopened-{cycle}",
            )
        )
        results.append(reopened_result)
        current = reopened

    assignment_object_paths = {
        event_payload_object_path(result.object_sha256)
        for result in results
    }
    assignment_object_reads: list[str] = []
    original_read_file = port.read_file

    def counted_read_file(commit_sha: str, file_path: str):
        if file_path in assignment_object_paths:
            assignment_object_reads.append(file_path)
        return original_read_file(commit_sha, file_path)

    monkeypatch.setattr(port, "read_file", counted_read_file)

    audit = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
    )

    assert audit.complete is True
    assert audit.event_count == len(results)
    assert audit.facet_assignment_events_verified == len(results)
    # Each event's payload is read once and its immediate predecessor is
    # resolved a bounded number of times. Restarting the chain walk for every
    # page would exceed this linear ceiling by a wide margin.
    assert len(assignment_object_reads) <= 4 * len(results) + 8





def test_v3_reader_rejects_unproven_supersession_before_consuming_confirmed_assignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory.reader import MemoryReadError, MemoryReader

    port = _candidate_port()
    initial_taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    proposal_time = "2026-12-13T05:00:00Z"
    taxonomy_proposal = json.loads(
        port.read_file(port.head, "memory/v1/taxonomy/core-v1.json")
    )
    taxonomy_proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_taxonomy_sha,
        },
        "description": "Synthetic active taxonomy for Reader successor provenance.",
        "review": None,
    })
    store.propose_taxonomy_v3(
        taxonomy_proposal,
        event_id="store-v3-reader-successor-provenance-taxonomy-proposal",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=proposal_time,
    )
    activated_at = "2026-12-13T05:01:00Z"
    activated = store.activate_taxonomy_v3(
        taxonomy_id="sfra.core",
        version=2,
        reviewer="synthetic-owner",
        reviewed_at=activated_at,
        event_id="store-v3-reader-successor-provenance-taxonomy-activation",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=activated_at,
    )

    source_commit = "a" * 40
    artifact_created_at = "2026-12-13T05:02:00Z"
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": artifact_created_at,
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": source_commit,
            "scope": "synthetic-reader-successor-provenance/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    artifact_result = store.append_artifact_payload_v3(
        artifact,
        b"synthetic artifact for Reader successor provenance",
        event_id="store-v3-reader-successor-provenance-artifact",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=artifact_created_at,
    )
    persisted_artifact = json.loads(
        port.read_file(artifact_result.commit_sha, artifact_result.object_path)
    )

    proposal_time = "2026-12-13T05:03:00Z"
    proposal = _v3_assignment_with_taxonomy(
        activated.object_sha256,
        state="proposed",
        origin="model",
        created_at=proposal_time,
    )
    proposal["taxonomy"].update({
        "taxonomy_id": "sfra.core",
        "version": 2,
        "taxonomy_sha256": activated.object_sha256,
    })
    proposal["target"].update({
        "target_id": artifact_result.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": source_commit,
    })
    proposal["assignment_id"] = logical_record_id(proposal, "assignment_id")
    proposed = store.append_record_v3(
        **_v3_assignment_args(
            proposal,
            "store-v3-reader-successor-provenance-proposal",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )

    assignment_time = "2026-12-13T05:03:30Z"
    assignment = _v3_assignment_with_taxonomy(
        activated.object_sha256,
        state="confirmed",
        origin="reviewer",
        created_at=assignment_time,
        supersedes=proposal["assignment_id"],
        review={
            "reviewer": "synthetic-owner",
            "reviewed_at": assignment_time,
            "outcome": "confirmed",
        },
    )
    assignment["taxonomy"].update({
        "taxonomy_id": "sfra.core",
        "version": 2,
        "taxonomy_sha256": activated.object_sha256,
    })
    assignment["target"].update({
        "target_id": artifact_result.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": source_commit,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    assigned = store.append_record_v3(
        **_v3_assignment_args(
            assignment,
            "store-v3-reader-successor-provenance-confirmed-assignment",
            actor_type="user",
            actor_id="synthetic-owner",
        )
    )

    superseded_at = "2026-12-13T05:04:00Z"
    superseded = dict(assignment)
    superseded.update({
        "state": "superseded",
        "origin": "reviewer",
        "created_at": superseded_at,
        "supersedes": assignment["assignment_id"],
        "review": {
            "reviewer": "synthetic-owner",
            "reviewed_at": superseded_at,
            "outcome": "rejected",
        },
    })
    superseded["assignment_id"] = logical_record_id(superseded, "assignment_id")
    appended_successor = store.append_record_v3(
        **_v3_assignment_args(
            superseded,
            "store-v3-reader-successor-provenance-superseded",
            actor_type="user",
            actor_id="synthetic-owner",
        )
    )
    assert appended_successor.sequence == assigned.sequence + 1

    # A legitimate owner-authorized successor consumes the confirmed
    # predecessor in facet queries.
    valid_result = MemoryReader(port).query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("confirmed",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_successor.commit_sha,
    )
    assert valid_result["results"] == []
    assert valid_result["total_matches"] == 0

    # A proposal may reopen the cardinality-one slot after the owner has
    # explicitly superseded the previous assignment.
    reopened_at = "2026-12-13T05:05:00Z"
    reopened = dict(superseded)
    reopened.update({
        "state": "proposed",
        "origin": "model",
        "created_at": reopened_at,
        "value": "artifact.kind.two",
        "supersedes": superseded["assignment_id"],
        "review": None,
    })
    reopened["assignment_id"] = logical_record_id(reopened, "assignment_id")
    appended_reopen = store.append_record_v3(
        **_v3_assignment_args(
            reopened,
            "store-v3-reader-successor-provenance-reopen",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )
    reopened_result = MemoryReader(port).query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.two"}],
        states=("proposed",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_reopen.commit_sha,
    )
    assert reopened_result["total_matches"] == 1

    # A sidecar-v1 reader can authenticate legacy review decisions, but its
    # old counter semantics cannot authorize proposal-continuation edges.
    legacy_reader = MemoryReader(port)
    original_load_context = legacy_reader._load_candidate_assignment_event_context

    def load_legacy_lineage_context(head, expected_assignment_count):
        context = original_load_context(head, expected_assignment_count)
        return {**context, "supports_reopen": False}

    monkeypatch.setattr(
        legacy_reader,
        "_load_candidate_assignment_event_context",
        load_legacy_lineage_context,
    )
    with pytest.raises(
        MemoryReadError,
        match="v2 facet assignment does not validate against its exact taxonomy or lineage",
    ):
        legacy_reader.query_memory_records(
            [{"facet_id": "artifact.kind", "value": "artifact.kind.two"}],
            states=("proposed",),
            families=("artifacts",),
            limit=10,
            commit_sha=appended_reopen.commit_sha,
        )

    # Tamper only with the exact EventRecord actor delivered to the Reader.
    # The assignment and lineage bytes remain intact, so the public query
    # must reject unauthenticated provenance before predecessor suppression.
    reader = MemoryReader(port)
    original_read_event = reader._read_candidate_assignment_event

    def tamper_successor_actor(head, provenance, candidate, candidate_sha256):
        reference, event = original_read_event(
            head,
            provenance,
            candidate,
            candidate_sha256,
        )
        if candidate.get("assignment_id") == superseded["assignment_id"]:
            event = dict(event)
            event["actor"] = {
                "actor_type": "assistant",
                "actor_id": "synthetic-model",
            }
        return reference, event

    monkeypatch.setattr(
        reader,
        "_read_candidate_assignment_event",
        tamper_successor_actor,
    )
    with pytest.raises(
        MemoryReadError,
        match="candidate facet-assignment successor lacks valid provenance or transition semantics",
    ):
        reader.query_memory_records(
            [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
            states=("confirmed",),
            families=("artifacts",),
            limit=10,
            commit_sha=appended_successor.commit_sha,
        )






def test_v3_store_assignment_predecessor_reads_scale_linearly_with_long_successor_chain() -> None:
    assignment_count = 48
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    assignment_object_paths: set[str] = set()
    assignment_object_reads: list[str] = []
    # The candidate port's exact-read capability is read_file_streaming;
    # _read_exact_candidate_file prefers that method over read_file. Count at
    # the capability actually used by Store, not only at the legacy fallback.
    original_streaming_read = port.read_file_streaming

    def count_assignment_object_reads(commit_sha: str, path: str):
        if path in assignment_object_paths:
            assignment_object_reads.append(path)
        return original_streaming_read(commit_sha, path)

    port.read_file_streaming = count_assignment_object_reads

    def created_at(sequence: int) -> str:
        return f"2026-12-13T04:{sequence // 60:02d}:{sequence % 60:02d}Z"

    previous = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="proposed",
        origin="model",
        value="artifact.kind.one",
        created_at=created_at(0),
    )
    first_result = store.append_record_v3(
        **_v3_assignment_args(
            previous,
            "store-v3-store-linear-read-budget-000",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )
    results = [first_result]
    assignment_object_paths.add(first_result.object_path)

    for sequence in range(1, assignment_count):
        current = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            state="proposed",
            origin="rule",
            value="artifact.kind.one",
            created_at=created_at(sequence),
            supersedes=previous["assignment_id"],
        )
        result = store.append_record_v3(
            **_v3_assignment_args(
                current,
                f"store-v3-store-linear-read-budget-{sequence:03d}",
                actor_type="system",
                actor_id="synthetic-rule-engine",
            )
        )
        results.append(result)
        assignment_object_paths.add(result.object_path)
        previous = current

    assert len(assignment_object_paths) == assignment_count
    # Store append uses the latest cardinality leaf as its prior reference.
    # Re-reading the whole predecessor chain on every append would grow
    # quadratically; each historical assignment should be touched only a
    # constant number of times over the entire 48-event write sequence.
    assert 0 < len(assignment_object_reads) <= 8 * assignment_count + 8
    assert max(
        assignment_object_reads.count(path)
        for path in assignment_object_paths
    ) <= 8
    assert results[-1].sequence == assignment_count
    assert port.commits == assignment_count



def test_v3_auditor_assignment_predecessor_reads_scale_linearly_with_long_successor_chain() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    assignment_count = 64
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    def created_at(sequence: int) -> str:
        return f"2026-12-13T04:{sequence // 60:02d}:{sequence % 60:02d}Z"

    previous = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="proposed",
        origin="model",
        value="artifact.kind.one",
        created_at=created_at(0),
    )
    appended = [
        store.append_record_v3(
            **_v3_assignment_args(
                previous,
                "store-v3-lineage-read-budget-000",
                actor_type="assistant",
                actor_id="synthetic-model",
            )
        )
    ]

    for sequence in range(1, assignment_count):
        current = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            state="proposed",
            origin="rule",
            value="artifact.kind.one",
            created_at=created_at(sequence),
            supersedes=previous["assignment_id"],
        )
        appended.append(
            store.append_record_v3(
                **_v3_assignment_args(
                    current,
                    f"store-v3-lineage-read-budget-{sequence:03d}",
                    actor_type="system",
                    actor_id="synthetic-rule-engine",
                )
            )
        )
        previous = current

    assignment_object_paths = {
        event_payload_object_path(result.object_sha256)
        for result in appended
    }
    assert len(assignment_object_paths) == assignment_count

    # Count exact immutable assignment-object fetches during Auditor replay.
    # B+ node, EventRecord and sidecar reads are deliberately excluded.
    original_budgeted_read = port.read_file_streaming_with_budget
    assignment_object_reads: list[str] = []

    def track_budgeted_read(commit_sha, path, *, tree_get_budget):
        if path in assignment_object_paths:
            assignment_object_reads.append(path)
        return original_budgeted_read(
            commit_sha,
            path,
            tree_get_budget=tree_get_budget,
        )

    port.read_file_streaming_with_budget = track_budgeted_read

    audit = audit_event_ledger_stream(
        port,
        appended[-1].commit_sha,
        page_size=16,
    )

    assert audit.complete is True
    assert audit.event_count == audit.verified_event_count == assignment_count
    assert audit.facet_assignment_events_verified == assignment_count
    assert audit.facet_assignment_reviews_verified == 0
    # Each event reads its own immutable assignment plus a constant number of
    # immediate-predecessor references (cardinality validation and transition
    # provenance). The fixed allowance covers final first/current-root checks.
    # A full predecessor-chain rescan would exceed this bound by a wide margin.
    assert 0 < len(assignment_object_reads) <= 4 * assignment_count + 8
    assert max(
        assignment_object_reads.count(path)
        for path in assignment_object_paths
    ) <= 4



def test_v3_reader_rejects_event_head_tail_digest_mismatch_before_assignment_reads(
    monkeypatch,
) -> None:
    from sfra_memory.event_ledger import EVENT_LEDGER_HEAD_PATH
    from sfra_memory.reader import MemoryReadError, MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="proposed",
        origin="model",
        created_at="2026-12-13T04:55:00Z",
    )
    appended = store.append_record_v3(
        **_v3_assignment_args(
            assignment,
            "store-v3-reader-event-head-tail-digest-mismatch",
        )
    )
    original_read_file = port.read_file

    def corrupt_event_head_tail(commit_sha: str, file_path: str):
        raw = original_read_file(commit_sha, file_path)
        if file_path != EVENT_LEDGER_HEAD_PATH:
            return raw
        assert raw is not None
        head = json.loads(raw)
        head["event_sha256"] = "sha256:" + "f" * 64
        return canonical_json_bytes(head)

    monkeypatch.setattr(port, "read_file", corrupt_event_head_tail)

    with pytest.raises(
        MemoryReadError,
        match="EventLedger HEAD tail digest disagrees with its ordered index",
    ):
        MemoryReader(port).list_facet_assignments(commit_sha=appended.commit_sha)






def test_v3_reader_replays_assignment_successors_by_event_sequence_not_digest_order() -> None:
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    first = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="proposed",
        origin="model",
        value="artifact.kind.one",
        created_at="2026-12-13T04:00:00Z",
    )
    first_result = store.append_record_v3(
        **_v3_assignment_args(
            first,
            "store-v3-reader-digest-order-first",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )

    # Find a valid successor whose immutable object digest sorts before its predecessor.
    # The catalogue iterator has its own ordering contract, so the Reader is
    # tested below with an explicitly reversed digest input instead.
    successor = None
    successor_sha = None
    for attempt in range(256):
        candidate = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            state="proposed",
            origin="rule",
            value=first["value"],
            created_at=f"2026-12-13T04:{1 + attempt // 60:02d}:{attempt % 60:02d}Z",
            supersedes=first["assignment_id"],
        )
        candidate_sha = content_digest(canonical_json_bytes(candidate))
        if candidate_sha < first_result.object_sha256:
            successor = candidate
            successor_sha = candidate_sha
            break
    assert successor is not None
    assert successor_sha is not None
    assert successor_sha < first_result.object_sha256

    successor_result = store.append_record_v3(
        **_v3_assignment_args(
            successor,
            "store-v3-reader-digest-order-successor",
            actor_type="system",
            actor_id="synthetic-rule-engine",
        )
    )
    assert [first_result.sequence, successor_result.sequence] == [1, 2]

    reader = MemoryReader(port)
    head, catalogue = reader._snapshot(
        successor_result.commit_sha,
        allow_v2=True,
    )
    taxonomy = reader._load_current_taxonomy(head, catalogue)
    catalogue_digests = reader._catalogue_family_digests(
        head,
        catalogue,
        "facet_assignments",
        maximum=100,
    )
    assert set(catalogue_digests) == {
        successor_result.object_sha256,
        first_result.object_sha256,
    }
    # Supply digest order opposite to the EventLedger append order and
    # opposite to the catalogue's lexicographic order. Reader must replay by
    # authenticated EventRecord sequence, not trust the supplied digest order.
    reversed_digest_input = [
        first_result.object_sha256,
        successor_result.object_sha256,
    ]
    assert reversed_digest_input != sorted(reversed_digest_input)

    assignments = reader._candidate_v2_facet_assignments(
        head,
        catalogue,
        taxonomy,
        digests=reversed_digest_input,
    )
    assert [record["assignment_id"] for _digest, record in assignments] == [
        first["assignment_id"],
        successor["assignment_id"],
    ]
    assert [digest for digest, _record in assignments] == [
        first_result.object_sha256,
        successor_result.object_sha256,
    ]
    assert reader._validated_assignment_successor_ids[head] == frozenset({
        successor["assignment_id"],
    })



def test_v3_reader_and_auditor_reject_mixed_lineage_head_and_root_versions() -> None:
    from sfra_memory.event_ledger import (
        EventLedgerStreamAuditError,
        audit_event_ledger_stream,
    )
    from sfra_memory.reader import MemoryReadError, MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)
    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="proposed",
        origin="model",
        created_at="2026-12-13T05:10:00Z",
    )
    appended = store.append_record_v3(
        **_v3_assignment_args(
            assignment,
            "store-v3-mixed-lineage-head-root-version",
        )
    )

    snapshot = port.snapshots[appended.commit_sha]
    sidecar_head = json.loads(snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    assert sidecar_head["format"] == "sfra.memory.facet-assignment-lineage-head.v2"
    sidecar_head["format"] = "sfra.memory.facet-assignment-lineage-head.v1"
    sidecar_head["schema_version"] = 1
    snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = canonical_json_bytes(sidecar_head)

    with pytest.raises(
        MemoryReadError,
        match="HEAD/root schema versions do not match",
    ):
        MemoryReader(port).list_facet_assignments(commit_sha=appended.commit_sha)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="lineage HEAD/root validation failed",
    ):
        audit_event_ledger_stream(port, appended.commit_sha)






def test_v3_reader_uses_bounded_predecessor_and_cardinality_validation_contexts(
    monkeypatch,
) -> None:
    from sfra_memory import reader as reader_module
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(port.read_file(port.head, taxonomy_path))
    facet = next(
        item for item in taxonomy["facets"]
        if item.get("facet_id") == "artifact.kind"
    )
    facet["cardinality"] = "one"
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)
    port.snapshots[port.head][taxonomy_path] = taxonomy_bytes
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(port.read_file(port.head, catalogue_path))
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    port.snapshots[port.head][catalogue_path] = canonical_json_bytes(catalogue)

    store = MemoryStore(port)
    first = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="proposed",
        origin="model",
        value="artifact.kind.one",
        created_at="2026-12-13T04:10:00Z",
    )
    first_result = store.append_record_v3(
        **_v3_assignment_args(
            first,
            "store-v3-reader-bounded-context-first",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )
    previous = first
    assignment_count = 17
    for sequence in range(1, assignment_count):
        current = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            state="proposed",
            origin="rule",
            value="artifact.kind.one",
            created_at=f"2026-12-13T04:{10 + sequence:02d}:00Z",
            supersedes=previous["assignment_id"],
        )
        result = store.append_record_v3(
            **_v3_assignment_args(
                current,
                f"store-v3-reader-bounded-context-{sequence:03d}",
                actor_type="system",
                actor_id="synthetic-rule-engine",
            )
        )
        previous = current
    assert result.sequence == assignment_count

    # Add independent cardinality-one groups. A Reader that passes every
    # globally active assignment to validate_facet_assignment() will now
    # accumulate an increasingly large context even though these targets are
    # unrelated. The bounded implementation must look up only the exact
    # (facet_id, target_type, target_id) group.
    independent_count = 24
    for independent_sequence in range(independent_count):
        total_minutes = 40 + independent_sequence
        independent = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            state="proposed",
            origin="model",
            value="artifact.kind.one",
            created_at=(
                f"2026-12-13T{4 + total_minutes // 60:02d}:"
                f"{total_minutes % 60:02d}:00Z"
            ),
        )
        independent["target"]["target_id"] = (
            f"artifact-reader-bounded-independent-{independent_sequence:03d}"
        )
        independent["assignment_id"] = logical_record_id(
            independent,
            "assignment_id",
        )
        result = store.append_record_v3(
            **_v3_assignment_args(
                independent,
                f"store-v3-reader-bounded-context-independent-{independent_sequence:03d}",
                actor_type="assistant",
                actor_id="synthetic-model",
            )
        )
    assert result.sequence == assignment_count + independent_count

    assignment_context_sizes: list[int] = []
    transition_context_sizes: list[int] = []
    original_validate_assignment = reader_module.validate_facet_assignment
    original_validate_reopen = reader_module.validate_assignment_reopen_transition

    def track_assignment_context(
        assignment,
        current_taxonomy,
        *,
        existing_assignments=(),
        allow_proposal_continuation=False,
    ):
        context = tuple(existing_assignments)
        assignment_context_sizes.append(len(context))
        assert len(context) <= 1
        return original_validate_assignment(
            assignment,
            current_taxonomy,
            existing_assignments=context,
            allow_proposal_continuation=allow_proposal_continuation,
        )

    def track_transition_context(
        assignment,
        existing_assignments,
        *,
        actor_type,
        actor_id,
        event_created_at,
        taxonomy_continuity_validated=False,
    ):
        context = tuple(existing_assignments)
        transition_context_sizes.append(len(context))
        assert len(context) == 1
        return original_validate_reopen(
            assignment,
            context,
            actor_type=actor_type,
            actor_id=actor_id,
            event_created_at=event_created_at,
            taxonomy_continuity_validated=taxonomy_continuity_validated,
        )

    monkeypatch.setattr(
        reader_module,
        "validate_facet_assignment",
        track_assignment_context,
    )
    monkeypatch.setattr(
        reader_module,
        "validate_assignment_reopen_transition",
        track_transition_context,
    )

    reader = MemoryReader(port)
    head, current_catalogue = reader._snapshot(result.commit_sha, allow_v2=True)
    current_taxonomy = reader._load_current_taxonomy(head, current_catalogue)
    assignment_items = reader._candidate_v2_facet_assignments(
        head,
        current_catalogue,
        current_taxonomy,
    )

    assert len(assignment_items) == assignment_count + independent_count
    assert assignment_context_sizes == (
        [0] + [1] * (assignment_count - 1) + [0] * independent_count
    )
    assert transition_context_sizes == [1] * (assignment_count - 1)




def test_v3_streaming_encoder_matches_canonical_json_for_deep_valid_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import store as store_module

    monkeypatch.setattr(store_module, "_MAX_STREAMING_JSON_DEPTH", 4096)

    nested: dict[str, object] = {"leaf": "canonical"}
    for index in range(3000):
        nested = {"level": index, "nested": nested}

    value = [{"entry_type": "message", "nested": nested}]

    # canonical_json_bytes deliberately normalizes Python's recursive
    # json.dumps depth failure. Build the reference bytes iteratively so this
    # regression exercises a 3,000-level value without asking the recursive
    # serializer to encode the same structure.
    expected = bytearray(b'[{"entry_type":"message","nested":')
    for index in reversed(range(3000)):
        expected.extend(b'{"level":')
        expected.extend(str(index).encode("ascii"))
        expected.extend(b',"nested":')
    expected.extend(b'{"leaf":"canonical"}')
    expected.extend(b"}" * 3000)
    expected.extend(b"}]")

    actual = b"".join(
        store_module._iter_canonical_json_bytes(
            value,
            maximum_bytes=len(expected),
        )
    )
    assert actual == bytes(expected)


@pytest.mark.parametrize("failure_point", ["evolve", "validate"])
def test_v3_store_normalizes_recursive_chunked_entry_schema_validation_before_commit(
    failure_point: str,
    monkeypatch,
) -> None:
    record, additional = _chunked_interaction()
    port = _candidate_port()
    store = MemoryStore(port)
    original_head = port.head
    original_schema_validate = store._schema_validate

    class RecursiveEntryValidator:
        def validate(self, _item):
            if failure_point == "validate":
                raise RecursionError("synthetic jsonschema entry recursion overflow")

    class RootSchemaValidator:
        def __init__(self, schema):
            self.schema = schema

        def evolve(self, *, schema):
            assert schema is self.schema["properties"]["entries"]["items"]
            if failure_point == "evolve":
                raise RecursionError("synthetic jsonschema validator evolution overflow")
            return RecursiveEntryValidator()

    def schema_validate(head, schema_name, supplied, **kwargs):
        validator = original_schema_validate(head, schema_name, supplied, **kwargs)
        if schema_name == "interaction-record.schema.json":
            return RootSchemaValidator(validator.schema)
        return validator

    monkeypatch.setattr(store, "_schema_validate", schema_validate)

    with pytest.raises(
        MemoryStoreError,
        match="chunked interaction transcript entry exceeds the schema recursion limit",
    ):
        store.append_record_v3(
            **_append_args(
                f"store-v3-recursive-entry-schema-validation-{failure_point}",
                record,
                additional,
            )
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1




def test_v3_streaming_encoder_uses_bounded_builtin_dict_storage() -> None:
    from sfra_memory import store as store_module

    class HostileDict(dict):
        keys_called = False
        item_reads = 0

        def keys(self):
            self.keys_called = True
            return ["fabricated"] * 10_000

        def __getitem__(self, key):
            self.item_reads += 1
            raise AssertionError("streaming encoder must not dispatch to dict subclass overrides")

    nested = HostileDict({"value": 7})
    supplied = {"nested": nested}
    expected = canonical_json_bytes({"nested": {"value": 7}})

    actual = b"".join(
        store_module._iter_canonical_json_bytes(
            supplied,
            maximum_bytes=len(expected),
        )
    )

    assert actual == expected
    assert nested.keys_called is False
    assert nested.item_reads == 0




def test_v3_store_normalizes_second_pass_transcript_recursion_before_commit(monkeypatch) -> None:
    from sfra_memory import store as store_module

    monkeypatch.setattr(store_module, "_MAX_INLINE_INTERACTION_BYTES", 1)
    original_iter = store_module._iter_canonical_json_bytes
    calls = 0

    def recursive_on_second_pass(value, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RecursionError("synthetic second-pass recursion overflow")
        yield from original_iter(value, **kwargs)

    monkeypatch.setattr(
        store_module,
        "_iter_canonical_json_bytes",
        recursive_on_second_pass,
    )

    port = _candidate_port()
    original_head = port.head
    interaction = sample_interaction(content="bounded second-pass regression")

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript cannot be canonically serialized within the configured bounds",
    ):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id="store-v3-second-pass-recursion",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert calls == 2
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1

@pytest.mark.parametrize(
    "inline_threshold",
    [1, 1024 * 1024],
    ids=["chunked-path", "inline-path"],
)
@pytest.mark.parametrize(
    "container_location",
    [
        "entries-list",
        "entry-object",
        "nested-attachments-list",
        "nested-attachment-object",
    ],
)




def test_v3_interaction_container_subclasses_are_rejected_consistently(
    monkeypatch: pytest.MonkeyPatch,
    inline_threshold: int,
    container_location: str,
) -> None:
    import sfra_memory.store as store_module

    monkeypatch.setattr(
        store_module,
        "_MAX_INLINE_INTERACTION_BYTES",
        inline_threshold,
    )

    class HostileList(list):
        iteration_calls = 0

        def __iter__(self):
            type(self).iteration_calls += 1
            raise AssertionError("container validation must not dispatch to list subclass iteration")

        def __getitem__(self, index):
            raise AssertionError("container validation must not dispatch to list subclass indexing")

    class HostileDict(dict):
        iteration_calls = 0

        def __iter__(self):
            type(self).iteration_calls += 1
            raise AssertionError("container validation must not dispatch to dict subclass iteration")

        def items(self):
            raise AssertionError("container validation must not dispatch to dict subclass items")

    interaction = sample_interaction(content="bounded subclass parity")
    entry = dict(interaction["entries"][0])
    if container_location == "entries-list":
        interaction["entries"] = HostileList(interaction["entries"])
    elif container_location == "entry-object":
        interaction["entries"] = [HostileDict(entry)]
    elif container_location == "nested-attachments-list":
        entry["attachments"] = HostileList([
            {"media_type": "image/png", "reference": "attachment:synthetic"}
        ])
        interaction["entries"] = [entry]
    else:
        entry["attachments"] = [HostileDict({
            "media_type": "image/png",
            "reference": "attachment:synthetic",
        })]
        interaction["entries"] = [entry]

    port = _candidate_port()
    original_head = port.head
    if container_location == "entries-list":
        expected_error = ValueError
        expected_message = "interaction entries must be a list"
    elif container_location == "entry-object":
        expected_error = ValueError
        expected_message = "interaction entries must contain objects"
    else:
        expected_error = MemoryStoreError
        expected_message = (
            "interaction transcript cannot be canonically serialized within the configured bounds"
        )
    with pytest.raises(expected_error, match=expected_message):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id=f"store-v3-container-subclass-{inline_threshold}-{container_location}",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert HostileList.iteration_calls == 0
    assert HostileDict.iteration_calls == 0
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1




def test_v3_streaming_encoder_canonicalizes_str_subclass_keys_without_comparing_them() -> None:
    from sfra_memory import store as store_module

    class HostileStringKey(str):
        comparison_calls = 0

        def __lt__(self, other):
            type(self).comparison_calls += 1
            raise AssertionError("canonical key ordering must not invoke subclass comparison")

        def __gt__(self, other):
            type(self).comparison_calls += 1
            raise AssertionError("canonical key ordering must not invoke subclass comparison")

    hostile_entries = [{"plain": 0, HostileStringKey("hostile"): 1}]
    canonical_entries = [{"plain": 0, "hostile": 1}]

    assert (
        store_module._candidate_v3_interaction_entries_identity(hostile_entries)
        == store_module._candidate_v3_interaction_entries_identity(canonical_entries)
    )
    assert HostileStringKey.comparison_calls == 0




def test_v3_streaming_encoder_rejects_excessive_container_nesting() -> None:
    from sfra_memory.canonical import (
        CanonicalizationError,
        _MAX_CANONICAL_JSON_NESTING_DEPTH,
    )
    from sfra_memory.store import _iter_canonical_json_bytes

    value: list[object] = []
    cursor = value
    for _ in range(_MAX_CANONICAL_JSON_NESTING_DEPTH):
        child: list[object] = []
        cursor.append(child)
        cursor = child

    with pytest.raises(
        CanonicalizationError,
        match="configured streaming depth limit",
    ):
        for _fragment in _iter_canonical_json_bytes(value):
            pass


@pytest.mark.parametrize(
    "pass_number",
    [1, 2],
    ids=["size-and-digest-pass", "chunk-build-pass"],
)
@pytest.mark.parametrize(
    "mutation_kind",
    [
        "mapping-delete",
        "sequence-shrink",
        "mapping-add",
        "sequence-append",
        "mapping-replace",
    ],
    ids=[
        "mapping-key-deletion",
        "sequence-shrink",
        "mapping-key-addition",
        "sequence-append",
        "same-size-mapping-key-replacement-after-read",
    ],
)




def test_v3_streaming_transcript_normalizes_concurrent_container_mutation_before_commit(
    pass_number: int,
    mutation_kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import store as store_module

    if pass_number == 2:
        monkeypatch.setattr(store_module, "_MAX_INLINE_INTERACTION_BYTES", 1)

    original_iter = store_module._iter_canonical_json_bytes
    calls = 0

    def mutate_during_selected_pass(value, **kwargs):
        nonlocal calls
        calls += 1
        iterator = original_iter(value, **kwargs)
        if calls != pass_number:
            yield from iterator
            return

        # Each encoder call receives one exact transcript-entry mapping.
        entry = value
        assert isinstance(entry, dict)
        yield next(iterator)
        if mutation_kind == "mapping-replace":
            # "attachments" is serialized before the mutation. Replacing it
            # with a new key preserves the dictionary size.
            for fragment in iterator:
                yield fragment
                if fragment == b"]":
                    entry.pop("attachments")
                    entry["zz_replacement"] = []
                    break
            else:
                raise AssertionError("attachments value was not serialized")
        elif mutation_kind.startswith("mapping-"):
            yield next(iterator)
            if mutation_kind == "mapping-delete":
                entry.pop("speaker_id")
            else:
                entry["late_field"] = "added after key snapshot"
        elif mutation_kind == "sequence-shrink":
            interaction["entries"].clear()
        else:
            interaction["entries"].append(dict(interaction["entries"][0]))
        yield from iterator

    monkeypatch.setattr(
        store_module,
        "_iter_canonical_json_bytes",
        mutate_during_selected_pass,
    )

    port = _candidate_port()
    original_head = port.head
    interaction = sample_interaction(content="bounded transcript mutation regression")
    if mutation_kind == "mapping-replace":
        interaction["entries"][0]["attachments"] = []

    expected_error = (
        "interaction transcript cannot be canonically serialized within the configured bounds"
        if pass_number == 1 and mutation_kind in {"sequence-shrink", "sequence-append"}
        else (
            "interaction transcript changed while bounded size and digest were being measured"
            if pass_number == 1
            else "interaction transcript changed while bounded chunks were being built"
        )
    )
    with pytest.raises(MemoryStoreError, match=expected_error):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id=f"store-v3-transcript-mutation-{pass_number}-{mutation_kind}",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert calls == pass_number
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize(
    "pass_number",
    [1, 2],
    ids=["size-and-digest-pass", "chunk-build-pass"],
)
def test_v3_streaming_transcript_keeps_recursion_error_normalized(
    pass_number: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import store as store_module

    if pass_number == 2:
        monkeypatch.setattr(store_module, "_MAX_INLINE_INTERACTION_BYTES", 1)

    original_iter = store_module._iter_canonical_json_bytes
    calls = 0

    def fail_selected_pass(value, **kwargs):
        nonlocal calls
        calls += 1
        if calls == pass_number:
            raise RecursionError("synthetic bounded transcript recursion overflow")
        yield from original_iter(value, **kwargs)

    monkeypatch.setattr(
        store_module,
        "_iter_canonical_json_bytes",
        fail_selected_pass,
    )

    port = _candidate_port()
    original_head = port.head
    interaction = sample_interaction(content="bounded transcript recursion regression")

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript cannot be canonically serialized within the configured bounds",
    ):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id=f"store-v3-transcript-recursion-{pass_number}",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert calls == pass_number
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1




def test_v3_streaming_encoder_preflights_aggregate_key_bytes_before_sorting(monkeypatch):
    from sfra_memory import store as store_module

    monkeypatch.setattr(store_module, "_MAX_ARTIFACT_BYTES", 256)
    # A single large plain-string key exceeds the transcript byte ceiling
    # before its value is visited or the object key list is sorted.
    entry = {"k" * 1024: 0}
    port = _candidate_port()
    original_head = port.head
    interaction = sample_interaction(content="")
    interaction["entries"] = [entry]

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript exceeds the configured total size limit",
    ):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id="store-v3-object-key-byte-preflight",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize(
    "mutation_pass",
    [1, 2],
    ids=["after-measurement-before-chunk-build", "during-chunk-build"],
)
@pytest.mark.parametrize(
    "mutation_kind",
    ["mapping-value", "sequence-item"],
    ids=["same-size-mapping-value-update", "same-size-list-item-replacement"],
)




def test_v3_streaming_transcript_rejects_same_cardinality_mutation_between_passes(
    mutation_pass: int,
    mutation_kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import store as store_module

    monkeypatch.setattr(store_module, "_MAX_INLINE_INTERACTION_BYTES", 1)
    original_iter = store_module._iter_canonical_json_bytes
    calls = 0

    interaction = sample_interaction(content="same-cardinality mutation regression")
    original_speaker = interaction["entries"][0]["speaker_id"]
    observed_mutations: list[str] = []
    replacement_speaker = "x" * len(original_speaker)
    assert replacement_speaker != original_speaker

    def mutate_same_cardinality(entry: dict[str, object]) -> None:
        if mutation_kind == "mapping-value":
            entry["speaker_id"] = replacement_speaker
        else:
            replacement_entry = dict(entry)
            replacement_entry["speaker_id"] = replacement_speaker
            interaction["entries"][0] = replacement_entry
        observed_mutations.append(interaction["entries"][0]["speaker_id"])

    def mutate_during_selected_pass(value, *, maximum_bytes=None, **kwargs):
        nonlocal calls
        calls += 1
        iterator = original_iter(
            value,
            maximum_bytes=maximum_bytes,
            **kwargs,
        )
        if calls != mutation_pass:
            yield from iterator
            return

        if mutation_pass == 1:
            # Finish measurement against the old digest, then mutate the
            # shared nested transcript before the chunk-build pass.
            yield from iterator
            mutate_same_cardinality(value)
            return

        # The current entry mapping has already had its key snapshot captured.
        yield next(iterator)
        if mutation_kind == "mapping-value":
            yield next(iterator)
        mutate_same_cardinality(value)
        yield from iterator

    monkeypatch.setattr(
        store_module,
        "_iter_canonical_json_bytes",
        mutate_during_selected_pass,
    )

    port = _candidate_port()
    original_head = port.head
    original_commits = port.commits

    expected_error = (
        "interaction transcript cannot be canonically serialized within the configured bounds"
        if mutation_pass == 1 and mutation_kind == "sequence-item"
        else "interaction transcript changed while bounded chunks were being built"
    )
    with pytest.raises(MemoryStoreError, match=expected_error):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id=f"store-v3-same-cardinality-mutation-{mutation_pass}-{mutation_kind}",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    expected_calls = 1 if mutation_pass == 1 and mutation_kind == "sequence-item" else 2
    assert calls == expected_calls
    assert observed_mutations == [replacement_speaker]
    assert interaction["entries"][0]["speaker_id"] == replacement_speaker
    assert port.head == original_head
    assert port.commits == original_commits == 0
    assert len(port.snapshots) == 1


def test_v3_streaming_encoder_matches_independent_canonical_bytes_for_deep_valid_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import store as store_module

    monkeypatch.setattr(store_module, "_MAX_STREAMING_JSON_DEPTH", 4096)
    depth = 3000
    nested: dict[str, object] = {"leaf": "canonical"}
    for index in range(depth):
        nested = {"level": index, "nested": nested}

    value = [{"entry_type": "message", "nested": nested}]
    # Build the expected canonical byte stream independently. CPython's
    # json.dumps intentionally has a much smaller recursion bound, so using
    # canonical_json_bytes here would test that unrelated limit instead of the
    # iterative streaming encoder.
    expected_parts = [b'[{"entry_type":"message","nested":']
    for index in reversed(range(depth)):
        expected_parts.extend((
            b'{"level":',
            str(index).encode("ascii"),
            b',"nested":',
        ))
    expected_parts.append(b'{"leaf":"canonical"}')
    expected_parts.extend([b"}"] * depth)
    expected_parts.append(b"}]")
    expected = b"".join(expected_parts)

    actual = b"".join(
        store_module._iter_canonical_json_bytes(
            value,
            maximum_bytes=len(expected),
        )
    )
    assert actual == expected




def test_v3_auditor_shared_api_get_budget_scales_linearly_with_assignment_chain() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    def audit_chain(assignment_count: int) -> tuple[int, int]:
        port = _candidate_port()
        taxonomy_sha = _seed_v3_assignment_environment(port)
        store = MemoryStore(port)

        def created_at(sequence: int) -> str:
            return f"2026-12-13T04:{sequence // 60:02d}:{sequence % 60:02d}Z"

        previous = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            state="proposed",
            origin="model",
            value="artifact.kind.one",
            created_at=created_at(0),
        )
        appended = [
            store.append_record_v3(
                **_v3_assignment_args(
                    previous,
                    "store-v3-shared-api-get-budget-000",
                    actor_type="assistant",
                    actor_id="synthetic-model",
                )
            )
        ]
        for sequence in range(1, assignment_count):
            current = _v3_assignment_with_taxonomy(
                taxonomy_sha,
                state="proposed",
                origin="rule",
                value="artifact.kind.one",
                created_at=created_at(sequence),
                supersedes=previous["assignment_id"],
            )
            appended.append(
                store.append_record_v3(
                    **_v3_assignment_args(
                        current,
                        f"store-v3-shared-api-get-budget-{sequence:03d}",
                        actor_type="system",
                        actor_id="synthetic-rule-engine",
                    )
                )
            )
            previous = current

        assignment_object_paths = {
            event_payload_object_path(result.object_sha256)
            for result in appended
        }
        assert len(assignment_object_paths) == assignment_count

        # The synthetic adapter has no network. Model the real adapter's GET
        # accounting explicitly: one cached commit GET, one blob GET per exact
        # path, and one non-recursive Tree GET for each previously uncached
        # directory. Tree GETs consume the same parent API budget through the
        # GitTreeRequestBudget chain used by the production adapter.
        port.network_backed = True
        original_budgeted_read = port.read_file_streaming_with_budget
        budgeted_api_gets = 0
        exact_path_reads = 0
        assignment_object_reads: list[str] = []
        seen_commits: set[str] = set()
        seen_tree_prefixes: set[tuple[str, ...]] = set()

        def track_budgeted_read(
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget=None,
        ):
            nonlocal budgeted_api_gets, exact_path_reads
            if request_budget is None:
                pytest.fail("network-backed exact reads must share the invocation API GET budget")

            # GitHubGitDataPort caches the commit's root tree after its first
            # direct commit GET within this pinned audit invocation.
            if commit_sha not in seen_commits:
                request_budget.consume()
                seen_commits.add(commit_sha)
                budgeted_api_gets += 1

            # Model the uncached root/ancestor Tree GETs for this path.
            # Repeated exact reads below an already visited directory reuse the
            # same immutable tree-entry cache, just like the network adapter.
            path_parts = tuple(path.split("/"))
            for depth in range(len(path_parts)):
                directory_prefix = path_parts[:depth]
                if directory_prefix in seen_tree_prefixes:
                    continue
                tree_get_budget.consume()
                seen_tree_prefixes.add(directory_prefix)
                budgeted_api_gets += 1

            # The terminal immutable blob fetch is a direct GitHub GET and
            # therefore consumes the same invocation-wide API allowance.
            request_budget.consume()
            budgeted_api_gets += 1
            exact_path_reads += 1
            if path in assignment_object_paths:
                assignment_object_reads.append(path)

            return original_budgeted_read(
                commit_sha,
                path,
                tree_get_budget=tree_get_budget,
            )

        port.read_file_streaming_with_budget = track_budgeted_read
        audit = audit_event_ledger_stream(
            port,
            appended[-1].commit_sha,
            page_size=16,
            max_api_gets=4096,
        )

        assert audit.complete is True
        assert audit.event_count == audit.verified_event_count == assignment_count
        assert audit.facet_assignment_events_verified == assignment_count
        assert audit.facet_assignment_reviews_verified == 0
        assert audit.api_get_attempts == budgeted_api_gets
        assert audit.api_get_attempts == (
            len(seen_commits)
            + len(seen_tree_prefixes)
            + exact_path_reads
        )
        assert audit.api_get_attempts <= 4096
        assert 0 < len(assignment_object_reads) <= 4 * assignment_count + 8
        assert max(
            assignment_object_reads.count(object_path)
            for object_path in assignment_object_paths
        ) <= 4
        return audit.api_get_attempts, len(assignment_object_reads)

    small_budgeted_reads, small_assignment_reads = audit_chain(16)
    large_budgeted_reads, large_assignment_reads = audit_chain(64)

    # Quadrupling the chain length must not trigger predecessor-chain rescans.
    # A quadratic implementation would grow by roughly 16x, not by at most 5x.
    assert large_budgeted_reads <= 5 * small_budgeted_reads
    assert large_assignment_reads <= 5 * small_assignment_reads




def test_v3_writer_rejects_nested_record_mutation_between_identity_and_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import store as store_module

    port = _candidate_port()
    original_head = port.head
    interaction = sample_interaction(content="identity-bound snapshot before mutation")
    original_iter = store_module._iter_canonical_json_bytes
    calls = 0
    mutation = {"applied": False}

    def mutate_after_identity(value, **kwargs):
        nonlocal calls
        calls += 1
        yield from original_iter(value, **kwargs)
        # Pass 1 measures the inline transcript. Pass 2 computes the immutable
        # record identity. Mutate its shared nested value after that digest is
        # complete, before pass 3 serializes the record object.
        if calls == 2 and not mutation["applied"]:
            mutation["applied"] = True
            interaction["entries"][0]["content"] = (
                "different content inserted after the logical ID was computed"
            )

    monkeypatch.setattr(store_module, "_iter_canonical_json_bytes", mutate_after_identity)

    with pytest.raises(
        MemoryStoreError,
        match="record changed during canonical serialization",
    ):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id="store-v3-record-identity-mutation",
            actor_type="user",
            actor_id="synthetic-identity-test",
            created_at=interaction["created_at"],
        )

    assert mutation["applied"] is True
    assert calls == 4
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1



def test_v3_reader_rejects_unlinked_same_value_cardinality_assignment() -> None:
    from sfra_memory.reader import MemoryReadError, MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(port.read_file(port.head, taxonomy_path))
    facet = next(
        item for item in taxonomy["facets"]
        if item.get("facet_id") == "artifact.kind"
    )
    facet["cardinality"] = "one"
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)
    port.snapshots[port.head][taxonomy_path] = taxonomy_bytes
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(port.read_file(port.head, catalogue_path))
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    port.snapshots[port.head][catalogue_path] = canonical_json_bytes(catalogue)

    store = MemoryStore(port)
    first = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="proposed",
        origin="model",
        value="artifact.kind.one",
        created_at="2026-12-13T04:55:00Z",
    )
    first_result = store.append_record_v3(
        **_v3_assignment_args(
            first,
            "store-v3-reader-cardinality-unlinked-first",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )

    # Bypass only the candidate Store's semantic predecessor guard to create a
    # schema-valid, indexed EventRecord that skips the active group's tail.
    # Its value is deliberately identical, so cardinality conflict checks
    # alone are not sufficient to detect the broken lineage.
    store._validate_candidate_facet_assignment_append = (
        lambda *_args, **_kwargs: True
    )
    unlinked = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="proposed",
        origin="model",
        value="artifact.kind.one",
        created_at="2026-12-13T04:56:00Z",
    )
    assert unlinked["supersedes"] is None
    second_result = store.append_record_v3(
        **_v3_assignment_args(
            unlinked,
            "store-v3-reader-cardinality-unlinked-second",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )
    assert second_result.sequence == first_result.sequence + 1

    reader = MemoryReader(port)
    head, current_catalogue = reader._snapshot(
        second_result.commit_sha,
        allow_v2=True,
    )
    current_taxonomy = reader._load_current_taxonomy(head, current_catalogue)
    with pytest.raises(
        MemoryReadError,
        match="candidate cardinality-one assignment must continue its exact predecessor",
    ):
        reader._candidate_v2_facet_assignments(
            head,
            current_catalogue,
            current_taxonomy,
        )





def test_v3_reader_uses_bounded_context_across_multiple_cardinality_groups(
    monkeypatch,
) -> None:
    from sfra_memory import reader as reader_module
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(port.read_file(port.head, taxonomy_path))
    facet = next(
        item for item in taxonomy["facets"]
        if item.get("facet_id") == "artifact.kind"
    )
    facet["cardinality"] = "one"
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)
    port.snapshots[port.head][taxonomy_path] = taxonomy_bytes
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(port.read_file(port.head, catalogue_path))
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    port.snapshots[port.head][catalogue_path] = canonical_json_bytes(catalogue)

    store = MemoryStore(port)
    group_count = 4
    chain_length = 8
    previous_by_group: dict[int, dict[str, Any]] = {}
    total_assignments = 0

    def append_assignment(group: int, chain_step: int) -> dict[str, Any]:
        nonlocal total_assignments
        target_id = f"artifact-reader-cardinality-group-{group}"
        predecessor = previous_by_group.get(group)
        created_at = f"2026-12-13T04:30:{total_assignments:02d}Z"
        assignment = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            state="proposed",
            origin="model" if predecessor is None else "rule",
            value="artifact.kind.one",
            created_at=created_at,
            supersedes=(
                predecessor["assignment_id"]
                if predecessor is not None
                else None
            ),
        )
        assignment["target"]["target_id"] = target_id
        assignment["assignment_id"] = logical_record_id(
            assignment,
            "assignment_id",
        )
        result = store.append_record_v3(
            **_v3_assignment_args(
                assignment,
                f"store-v3-reader-multi-group-{total_assignments:03d}",
                actor_type="assistant" if predecessor is None else "system",
                actor_id="synthetic-model" if predecessor is None else "synthetic-rule-engine",
            )
        )
        previous_by_group[group] = assignment
        total_assignments += 1
        return assignment

    # Interleave independent chains so their active cardinality representatives
    # coexist throughout replay. Passing every active assignment as validation
    # context would grow with the number of target groups; the Reader must pass
    # only the representative for the current (facet, target type, target ID).
    for group in range(group_count):
        append_assignment(group, 0)
    for chain_step in range(1, chain_length):
        for group in range(group_count):
            append_assignment(group, chain_step)

    assert total_assignments == group_count * chain_length

    assignment_context_sizes: list[int] = []
    transition_context_sizes: list[int] = []
    original_validate_assignment = reader_module.validate_facet_assignment
    original_validate_reopen = reader_module.validate_assignment_reopen_transition

    def track_assignment_context(
        assignment,
        current_taxonomy,
        *,
        existing_assignments=(),
        allow_proposal_continuation=False,
    ):
        context = tuple(existing_assignments)
        assignment_context_sizes.append(len(context))
        assert len(context) <= 1
        return original_validate_assignment(
            assignment,
            current_taxonomy,
            existing_assignments=context,
            allow_proposal_continuation=allow_proposal_continuation,
        )

    def track_transition_context(
        assignment,
        existing_assignments,
        *,
        actor_type,
        actor_id,
        event_created_at,
        taxonomy_continuity_validated=False,
    ):
        context = tuple(existing_assignments)
        transition_context_sizes.append(len(context))
        assert len(context) == 1
        return original_validate_reopen(
            assignment,
            context,
            actor_type=actor_type,
            actor_id=actor_id,
            event_created_at=event_created_at,
            taxonomy_continuity_validated=taxonomy_continuity_validated,
        )

    monkeypatch.setattr(
        reader_module,
        "validate_facet_assignment",
        track_assignment_context,
    )
    monkeypatch.setattr(
        reader_module,
        "validate_assignment_reopen_transition",
        track_transition_context,
    )

    reader = MemoryReader(port)
    head, current_catalogue = reader._snapshot(port.head, allow_v2=True)
    current_taxonomy = reader._load_current_taxonomy(head, current_catalogue)
    assignment_items = reader._candidate_v2_facet_assignments(
        head,
        current_catalogue,
        current_taxonomy,
    )

    assert len(assignment_items) == total_assignments
    assert assignment_context_sizes == (
        [0] * group_count
        + [1] * (total_assignments - group_count)
    )
    assert transition_context_sizes == [1] * (
        group_count * (chain_length - 1)
    )




def test_v3_writer_revalidates_event_target_type_against_immutable_knowledge_snapshot() -> None:
    from collections.abc import Mapping

    port = _candidate_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)

    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/v3-snapshot-target/entity-a",
        "Synthetic snapshot target Entity A",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/v3-snapshot-target/entity-b",
        "Synthetic snapshot target Entity B",
    )
    for record, event_id in (
        (entity_a, "v3-snapshot-target-entity-a"),
        (entity_b, "v3-snapshot-target-entity-b"),
    ):
        store.append_record_v3(
            record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-registry-test",
            created_at=record["created_at"],
            target_type="entity",
        )

    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "immutable-target-snapshot"},
    )

    class SwitchingRecordMapping(Mapping):
        """Return an Entity kind for the early guard, then a Relation snapshot."""

        def __init__(self, early_record, serialized_record):
            self._current = early_record
            self._serialized_record = serialized_record
            self.switched = False

        def __getitem__(self, key):
            return self._current[key]

        def __iter__(self):
            if not self.switched:
                self._current = self._serialized_record
                self.switched = True
            return iter(self._current)

        def __len__(self):
            return len(self._current)

    switching_record = SwitchingRecordMapping(entity_a, relation)
    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)

    with pytest.raises(
        MemoryStoreError,
        match="entity/relation knowledge events require a matching target_type",
    ):
        store.append_record_v3(
            switching_record,
            record_kind="knowledge_record",
            event_id="v3-snapshot-target-type-race",
            actor_type="system",
            actor_id="synthetic-registry-test",
            created_at=relation["created_at"],
            target_type="entity",
        )

    assert switching_record.switched is True
    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots




def test_v3_writer_preserves_non_registry_knowledge_target_type() -> None:
    port = _candidate_port()
    _install_candidate_knowledge_schema(port)

    schema_path = "memory/v1/schemas/knowledge-record.schema.json"
    schema = json.loads(port.read_file(port.head, schema_path))
    schema["properties"]["record_kind"]["enum"].append("document")
    port.snapshots[port.head][schema_path] = canonical_json_bytes(schema)

    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "document",
        "created_at": "2026-12-13T03:00:00Z",
        "source": None,
        "body": {"label": "Synthetic document", "content": "Ordinary Knowledge target."},
        "facet_assignments": [],
        "provenance": [{"origin": "synthetic_fixture"}],
    }
    record["record_id"] = logical_record_id(record, "record_id")
    result = MemoryStore(port).append_record_v3(
        record,
        record_kind="knowledge_record",
        event_id="v3-ordinary-knowledge-document-target",
        actor_type="system",
        actor_id="synthetic-document-writer",
        created_at=record["created_at"],
        target_type="document",
    )

    event_bytes = port.read_file(
        result.commit_sha,
        event_record_path(result.event_sha256),
    )
    assert event_bytes is not None
    event = json.loads(event_bytes)
    assert event["target"] == {
        "target_type": "document",
        "target_id": record["record_id"],
    }




def test_v3_writer_rejects_unhashable_knowledge_record_kind_without_type_error() -> None:
    port = _candidate_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)

    record = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/v3-unhashable-record-kind",
        "Synthetic malformed Registry discriminator",
    )
    record["record_kind"] = []
    record["record_id"] = logical_record_id(record, "record_id")
    before_head = port.head
    before_commits = port.commits

    # Malformed JSON data must be rejected by the schema boundary, not by a
    # raw Python set-membership TypeError in the early target discriminator.
    with pytest.raises(MemorySchemaError):
        store.append_record_v3(
            record,
            record_kind="knowledge_record",
            event_id="v3-unhashable-knowledge-record-kind",
            actor_type="system",
            actor_id="synthetic-registry-test",
            created_at=record["created_at"],
            target_type="entity",
        )

    assert port.head == before_head
    assert port.commits == before_commits



def test_v3_reader_validates_historical_assignments_at_event_time_taxonomy_and_resets_cardinality() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader
    from sfra_memory.facet_assignment_lineage import (
        cardinality_group_key_for_assignment,
    )

    port = _candidate_port()
    taxonomy_v1_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    artifact_created_at = "2026-12-13T04:30:00Z"
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": artifact_created_at,
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    artifact_payload = b"synthetic artifact spanning a taxonomy version boundary"
    appended_artifact = store.append_artifact_payload_v3(
        artifact,
        artifact_payload,
        event_id="store-v3-taxonomy-boundary-artifact",
        actor_type="system",
        actor_id="synthetic-taxonomy-test",
        created_at=artifact_created_at,
    )
    persisted_artifact = json.loads(
        port.snapshots[appended_artifact.commit_sha][appended_artifact.object_path]
    )

    assignment_v1 = _v3_assignment_with_taxonomy(
        taxonomy_v1_sha,
        value="artifact.kind.one",
        created_at="2026-12-13T04:31:00Z",
    )
    assignment_v1["target"].update({
        "target_id": appended_artifact.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": "a" * 40,
    })
    assignment_v1["assignment_id"] = logical_record_id(assignment_v1, "assignment_id")
    appended_v1_assignment = store.append_record_v3(
        **_v3_assignment_args(
            assignment_v1,
            "store-v3-taxonomy-boundary-assignment-v1",
        )
    )
    assert appended_v1_assignment.sequence == 2

    proposal_time = "2026-12-13T04:32:00Z"
    taxonomy_proposal = json.loads(
        port.read_file(port.head, "memory/v1/taxonomy/core-v1.json")
    )
    taxonomy_proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": taxonomy_v1_sha,
        },
        "description": "A new immutable taxonomy revision with an independent assignment chain.",
        "review": None,
    })
    proposed_taxonomy = store.propose_taxonomy_v3(
        taxonomy_proposal,
        event_id="store-v3-taxonomy-boundary-proposal",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=proposal_time,
    )
    assert proposed_taxonomy.sequence == 3

    activated_at = "2026-12-13T04:33:00Z"
    activated_taxonomy = store.activate_taxonomy_v3(
        taxonomy_id="sfra.core",
        version=2,
        reviewer="synthetic-owner",
        reviewed_at=activated_at,
        event_id="store-v3-taxonomy-boundary-activation",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=activated_at,
    )
    assert activated_taxonomy.sequence == 4
    active_catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_v2_sha = active_catalogue["taxonomy"]["sha256"]
    assert active_catalogue["taxonomy"]["version"] == 2
    assert active_catalogue["taxonomy"]["status"] == "active"

    # The v1 assignment remains in append-only history and is validated
    # against the v1 EventLedger snapshot, but a taxonomy version transition
    # starts a fresh classification namespace.
    after_activation = MemoryReader(port).query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        families=("artifacts",),
        limit=10,
        commit_sha=activated_taxonomy.commit_sha,
    )
    assert after_activation["memory_commit_sha"] == activated_taxonomy.commit_sha
    assert after_activation["total_matches"] == 0
    assert after_activation["family_match_counts"] == {"artifacts": 0}
    assert after_activation["results"] == []

    assignment_v2 = _v3_assignment_with_taxonomy(
        taxonomy_v2_sha,
        value="artifact.kind.two",
        created_at="2026-12-13T04:34:00Z",
    )
    assignment_v2["taxonomy"]["version"] = 2
    assignment_v2["target"].update({
        "target_id": appended_artifact.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": "a" * 40,
    })
    assignment_v2["assignment_id"] = logical_record_id(assignment_v2, "assignment_id")
    appended_v2_assignment = store.append_record_v3(
        **_v3_assignment_args(
            assignment_v2,
            "store-v3-taxonomy-boundary-assignment-v2",
        )
    )
    assert appended_v2_assignment.sequence == 5

    current_result = MemoryReader(port).query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.two"}],
        states=("proposed",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_v2_assignment.commit_sha,
    )
    assert current_result["memory_commit_sha"] == appended_v2_assignment.commit_sha
    assert current_result["total_matches"] == 1
    assert current_result["family_match_counts"] == {"artifacts": 1}
    selected = current_result["results"][0]
    assert selected["record"]["artifact_id"] == appended_artifact.logical_id
    assert selected["facet_assignments"] == [assignment_v2]

    sidecar_head = json.loads(
        port.read_file(
            appended_v2_assignment.commit_sha,
            FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
        )
    )
    lineage_root = port.read_file(
        appended_v2_assignment.commit_sha,
        sidecar_head["lineage_root_path"],
    )
    lineage = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        appended_v2_assignment.commit_sha,
        lineage_root,
    )
    group_key = cardinality_group_key_for_assignment(
        assignment_v2,
        cardinality_one=True,
    )
    assert group_key is not None
    current_representative = lineage.get_cardinality_representative(group_key)
    assert current_representative is not None
    assert current_representative.sequence == appended_v2_assignment.sequence
    assert current_representative.assignment_sha256 == appended_v2_assignment.object_sha256
    assert lineage.assignment_event_count == 2
    assert lineage.assignment_id_count == 2
    assert lineage.cardinality_group_count == 1
    assert lineage.successor_edge_count == 0

    audit = audit_event_ledger_stream(
        port,
        appended_v2_assignment.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audit.complete is True
    assert audit.event_count == audit.verified_event_count == 5
    assert audit.facet_assignment_events_verified == 2
    assert audit.facet_assignment_reviews_verified == 0
    assert audit.orphan_facet_assignment_reference_count == 0



def test_v3_reader_validates_compatible_cross_version_assignment_successor_at_event_time() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    taxonomy_v1_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    artifact_created_at = "2026-12-13T05:30:00Z"
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": artifact_created_at,
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "b" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    artifact_payload = b"synthetic compatible cross-version assignment lineage"
    appended_artifact = store.append_artifact_payload_v3(
        artifact,
        artifact_payload,
        event_id="reader-cross-version-lineage-artifact",
        actor_type="system",
        actor_id="synthetic-taxonomy-test",
        created_at=artifact_created_at,
    )
    persisted_artifact = json.loads(
        port.snapshots[appended_artifact.commit_sha][appended_artifact.object_path]
    )

    assignment_v1 = _v3_assignment_with_taxonomy(
        taxonomy_v1_sha,
        value="artifact.kind.one",
        created_at="2026-12-13T05:31:00Z",
    )
    assignment_v1["target"].update({
        "target_id": appended_artifact.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": "b" * 40,
    })
    assignment_v1["assignment_id"] = logical_record_id(
        assignment_v1,
        "assignment_id",
    )
    appended_v1_assignment = store.append_record_v3(
        **_v3_assignment_args(
            assignment_v1,
            "reader-cross-version-lineage-v1-assignment",
        )
    )
    assert appended_v1_assignment.sequence == 2

    proposal_time = "2026-12-13T05:32:00Z"
    v2_proposal = json.loads(
        port.read_file(port.head, "memory/v1/taxonomy/core-v1.json")
    )
    v2_proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": taxonomy_v1_sha,
        },
        "description": "Synthetic v2 taxonomy with unchanged artifact.kind semantics.",
        "review": None,
    })
    proposed_taxonomy = store.propose_taxonomy_v3(
        v2_proposal,
        event_id="reader-cross-version-lineage-v2-proposal",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=proposal_time,
    )
    assert proposed_taxonomy.sequence == 3

    activation_time = "2026-12-13T05:33:00Z"
    activated_taxonomy = store.activate_taxonomy_v3(
        taxonomy_id="sfra.core",
        version=2,
        reviewer="synthetic-owner",
        reviewed_at=activation_time,
        event_id="reader-cross-version-lineage-v2-activation",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=activation_time,
    )
    assert activated_taxonomy.sequence == 4
    taxonomy_v2_sha = activated_taxonomy.object_sha256

    # Same target, facet and value continue across an exact compatible
    # taxonomy parent edge. The immutable taxonomy SHA changes, but the
    # transition is authorized by the complete EventLedger-verified chain.
    assignment_v2 = _v3_assignment_with_taxonomy(
        taxonomy_v2_sha,
        value="artifact.kind.one",
        created_at="2026-12-13T05:34:00Z",
    )
    assignment_v2["taxonomy"].update({
        "taxonomy_id": "sfra.core",
        "version": 2,
        "taxonomy_sha256": taxonomy_v2_sha,
    })
    assignment_v2["target"].update({
        "target_id": appended_artifact.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": "b" * 40,
    })
    assignment_v2["supersedes"] = assignment_v1["assignment_id"]
    assignment_v2["assignment_id"] = logical_record_id(
        assignment_v2,
        "assignment_id",
    )
    appended_v2_assignment = store.append_record_v3(
        **_v3_assignment_args(
            assignment_v2,
            "reader-cross-version-lineage-v2-successor",
        )
    )
    assert appended_v2_assignment.sequence == 5

    current_result = MemoryReader(port).query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_v2_assignment.commit_sha,
    )
    assert current_result["memory_commit_sha"] == appended_v2_assignment.commit_sha
    assert current_result["total_matches"] == 1
    assert current_result["family_match_counts"] == {"artifacts": 1}
    selected = current_result["results"][0]
    assert selected["record"]["artifact_id"] == appended_artifact.logical_id
    assert selected["facet_assignments"] == [assignment_v2]

    audited = audit_event_ledger_stream(
        port,
        appended_v2_assignment.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 5
    assert audited.facet_assignment_events_verified == 2
    assert audited.facet_assignment_reviews_verified == 0
    assert audited.facet_assignment_successor_edges_verified == 1
    assert audited.taxonomy_snapshots_verified == 3
    assert audited.orphan_taxonomy_snapshot_count == 0
    assert audited.orphan_facet_assignment_reference_count == 0





def test_v3_reader_validates_assignment_across_review_to_active_same_version() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    taxonomy_v1_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    artifact_created_at = "2026-12-13T05:40:00Z"
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": artifact_created_at,
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "c" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    artifact_payload = b"synthetic assignment across review-to-active taxonomy activation"
    appended_artifact = store.append_artifact_payload_v3(
        artifact,
        artifact_payload,
        event_id="reader-review-active-same-version-artifact",
        actor_type="system",
        actor_id="synthetic-taxonomy-test",
        created_at=artifact_created_at,
    )
    persisted_artifact = json.loads(
        port.snapshots[appended_artifact.commit_sha][appended_artifact.object_path]
    )

    assignment_v1 = _v3_assignment_with_taxonomy(
        taxonomy_v1_sha,
        value="artifact.kind.one",
        created_at="2026-12-13T05:41:00Z",
    )
    assignment_v1["target"].update({
        "target_id": appended_artifact.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": "c" * 40,
    })
    assignment_v1["assignment_id"] = logical_record_id(
        assignment_v1,
        "assignment_id",
    )
    appended_v1_assignment = store.append_record_v3(
        **_v3_assignment_args(
            assignment_v1,
            "reader-review-active-same-version-v1",
        )
    )
    assert appended_v1_assignment.sequence == 2

    proposal_time = "2026-12-13T05:42:00Z"
    v2_proposal = json.loads(
        port.read_file(port.head, "memory/v1/taxonomy/core-v1.json")
    )
    v2_proposal.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": taxonomy_v1_sha,
        },
        "description": "Synthetic v2 taxonomy for same-version activation lineage.",
        "review": None,
    })
    proposed_taxonomy = store.propose_taxonomy_v3(
        v2_proposal,
        event_id="reader-review-active-same-version-v2-proposal",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=proposal_time,
    )
    assert proposed_taxonomy.sequence == 3
    assert proposed_taxonomy.object_sha256 is not None

    # An assignment may be appended while the exact v2 snapshot is still in
    # review. Its next successor must be allowed to cross only the approved
    # review-to-active snapshot edge for the same taxonomy version.
    assignment_v2_review = _v3_assignment_with_taxonomy(
        proposed_taxonomy.object_sha256,
        value="artifact.kind.one",
        created_at="2026-12-13T05:43:00Z",
        supersedes=assignment_v1["assignment_id"],
    )
    assignment_v2_review["taxonomy"].update({
        "taxonomy_id": "sfra.core",
        "version": 2,
        "taxonomy_sha256": proposed_taxonomy.object_sha256,
    })
    assignment_v2_review["target"].update({
        "target_id": appended_artifact.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": "c" * 40,
    })
    assignment_v2_review["assignment_id"] = logical_record_id(
        assignment_v2_review,
        "assignment_id",
    )
    appended_v2_review_assignment = store.append_record_v3(
        **_v3_assignment_args(
            assignment_v2_review,
            "reader-review-active-same-version-review-assignment",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )
    assert appended_v2_review_assignment.sequence == 4

    activation_time = "2026-12-13T05:44:00Z"
    activated_taxonomy = store.activate_taxonomy_v3(
        taxonomy_id="sfra.core",
        version=2,
        reviewer="synthetic-owner",
        reviewed_at=activation_time,
        event_id="reader-review-active-same-version-v2-activation",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=activation_time,
    )
    assert activated_taxonomy.sequence == 5
    assert activated_taxonomy.object_sha256 is not None

    assignment_v2_active = _v3_assignment_with_taxonomy(
        activated_taxonomy.object_sha256,
        value="artifact.kind.one",
        created_at="2026-12-13T05:45:00Z",
        supersedes=assignment_v2_review["assignment_id"],
    )
    assignment_v2_active["taxonomy"].update({
        "taxonomy_id": "sfra.core",
        "version": 2,
        "taxonomy_sha256": activated_taxonomy.object_sha256,
    })
    assignment_v2_active["target"].update({
        "target_id": appended_artifact.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": "c" * 40,
    })
    assignment_v2_active["assignment_id"] = logical_record_id(
        assignment_v2_active,
        "assignment_id",
    )
    appended_v2_active_assignment = store.append_record_v3(
        **_v3_assignment_args(
            assignment_v2_active,
            "reader-review-active-same-version-active-assignment",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )
    assert appended_v2_active_assignment.sequence == 6
    assert appended_v2_active_assignment.commit_sha == port.head

    current_result = MemoryReader(port).query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_v2_active_assignment.commit_sha,
    )
    assert current_result["memory_commit_sha"] == appended_v2_active_assignment.commit_sha
    assert current_result["total_matches"] == 1
    assert current_result["family_match_counts"] == {"artifacts": 1}
    selected = current_result["results"][0]
    assert selected["record"]["artifact_id"] == appended_artifact.logical_id
    assert selected["facet_assignments"] == [assignment_v2_active]

    audited = audit_event_ledger_stream(
        port,
        appended_v2_active_assignment.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 6
    assert audited.facet_assignment_events_verified == 3
    assert audited.facet_assignment_reviews_verified == 0
    assert audited.facet_assignment_successor_edges_verified == 2
    assert audited.taxonomy_snapshots_verified == 3
    assert audited.orphan_taxonomy_snapshot_count == 0
    assert audited.orphan_facet_assignment_reference_count == 0

    # A subsequent taxonomy proposal replays the complete assignment history
    # through the V3 Store preflight. This must preserve both the v1→v2 parent
    # hop and the v2 review→active same-version snapshot edge.
    v3_proposal_time = "2026-12-13T05:46:00Z"
    v2_active_snapshot = json.loads(
        port.read_file(
            port.head,
            "memory/v1/taxonomy/core-v1.json",
        )
    )
    v3_proposal = dict(v2_active_snapshot)
    v3_proposal.update({
        "version": 3,
        "status": "review",
        "created_at": v3_proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 2,
            "sha256": activated_taxonomy.object_sha256,
        },
        "description": "Synthetic v3 proposal after a review-to-active assignment chain.",
        "review": None,
    })
    appended_v3_proposal = store.propose_taxonomy_v3(
        v3_proposal,
        event_id="reader-review-active-same-version-v3-proposal",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=v3_proposal_time,
    )
    assert appended_v3_proposal.sequence == 7
    assert appended_v3_proposal.commit_sha == port.head

    after_proposal = MemoryReader(port).query_memory_records(
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        families=("artifacts",),
        limit=10,
        commit_sha=appended_v3_proposal.commit_sha,
    )
    assert after_proposal["memory_commit_sha"] == appended_v3_proposal.commit_sha
    assert after_proposal["total_matches"] == 0
    assert after_proposal["family_match_counts"] == {"artifacts": 0}
    assert after_proposal["results"] == []

    preflight_replay_audit = audit_event_ledger_stream(
        port,
        appended_v3_proposal.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert preflight_replay_audit.complete is True
    assert preflight_replay_audit.event_count == preflight_replay_audit.verified_event_count == 7
    assert preflight_replay_audit.facet_assignment_events_verified == 3
    assert preflight_replay_audit.facet_assignment_reviews_verified == 0
    assert preflight_replay_audit.facet_assignment_successor_edges_verified == 2
    assert preflight_replay_audit.taxonomy_snapshots_verified == 4
    assert preflight_replay_audit.orphan_taxonomy_snapshot_count == 0
    assert preflight_replay_audit.orphan_facet_assignment_reference_count == 0


def test_v3_rejected_assignment_releases_cardinality_slot_and_preserves_auditable_chain() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.facet_assignment_lineage import (
        FacetAssignmentLineageIndex,
        cardinality_group_key_for_assignment,
    )
    from sfra_memory.facet_engine import filter_candidates_by_facets
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    first = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-14T01:00:00Z",
    )
    first_result = store.append_record_v3(
        **_v3_assignment_args(first, "store-v3-rejected-reopen-first-proposal")
    )

    rejected_at = "2026-12-14T01:01:00Z"
    rejected = dict(first)
    rejected.update({
        "state": "rejected",
        "origin": "reviewer",
        "created_at": rejected_at,
        "supersedes": first["assignment_id"],
        "review": {
            "reviewer": "synthetic-owner",
            "reviewed_at": rejected_at,
            "outcome": "rejected",
        },
    })
    rejected["assignment_id"] = logical_record_id(rejected, "assignment_id")
    rejected_result = store.append_record_v3(
        **_v3_assignment_args(
            rejected,
            "store-v3-rejected-reopen-owner-decision",
            actor_type="user",
            actor_id="synthetic-owner",
        )
    )

    reopened = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.two",
        origin="model",
        created_at="2026-12-14T01:02:00Z",
        supersedes=rejected["assignment_id"],
    )
    reopened_result = store.append_record_v3(
        **_v3_assignment_args(
            reopened,
            "store-v3-rejected-reopen-new-proposal",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )

    assert [
        first_result.sequence,
        rejected_result.sequence,
        reopened_result.sequence,
    ] == [1, 2, 3]
    assert port.head == reopened_result.commit_sha

    sidecar = json.loads(
        port.read_file(reopened_result.commit_sha, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
    )
    lineage_root = port.read_file(
        reopened_result.commit_sha,
        sidecar["lineage_root_path"],
    )
    lineage = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        reopened_result.commit_sha,
        lineage_root,
    )
    assert lineage.assignment_event_count == 3
    assert lineage.assignment_id_count == 3
    assert lineage.successor_edge_count == 2
    assert lineage.reviewed_successor_count == 1
    assert lineage.cardinality_group_count == 1
    group_key = cardinality_group_key_for_assignment(first, cardinality_one=True)
    assert group_key is not None
    current = lineage.get_cardinality_representative(group_key)
    assert current is not None
    assert current.sequence == reopened_result.sequence
    assert current.assignment_sha256 == reopened_result.object_sha256

    audit = audit_event_ledger_stream(
        port,
        reopened_result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audit.complete is True
    assert audit.event_count == audit.verified_event_count == 3
    assert audit.facet_assignment_events_verified == 3
    assert audit.facet_assignment_reviews_verified == 1
    assert audit.orphan_facet_assignment_reference_count == 0

    reader = MemoryReader(port)
    head, catalogue = reader._snapshot(reopened_result.commit_sha, allow_v2=True)
    taxonomy = reader._load_current_taxonomy(head, catalogue)
    assignments = reader._candidate_v2_facet_assignments(head, catalogue, taxonomy)
    assert len(assignments) == 3  # full immutable assignment history remains loaded
    successors = reader._validated_assignment_successor_ids[head]
    assert len(successors) == 2
    candidate = {"facet_assignments": [assignment for _digest, assignment in assignments]}
    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        taxonomy=taxonomy,
        validated_successor_assignment_ids=successors,
    ) == []
    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "artifact.kind", "value": "artifact.kind.two"}],
        states=("proposed",),
        taxonomy=taxonomy,
        validated_successor_assignment_ids=successors,
    ) == [candidate]

@pytest.mark.parametrize("record_kind", ["knowledge_record", "facet_assignment"])
@pytest.mark.parametrize(
    "mapping_kind",
    [
        "custom_mapping",
        "dict_subclass",
        "dict_subclass_virtual_iterator",
        "custom_mapping_hostile_len",
    ],
)
def test_v3_non_payload_append_rejects_underreported_additional_objects(
    record_kind: str,
    mapping_kind: str,
) -> None:
    from collections.abc import Mapping

    class UnderreportedMapping(Mapping):
        def __init__(self) -> None:
            self.iterated = 0
            self.looked_up: list[str] = []

        def __iter__(self):
            self.iterated += 1
            yield "memory/v1/artifacts/chunks/ignored.bin"

        def __len__(self) -> int:
            return 0

        def __getitem__(self, key: str) -> bytes:
            self.looked_up.append(key)
            raise AssertionError("forbidden payload values must not be retrieved")

    class UnderreportedDict(dict):
        def __len__(self) -> int:
            return 0

    class VirtualKeyDict(dict):
        def __init__(self) -> None:
            super().__init__()
            self.iterated = 0
            self.looked_up: list[str] = []

        def __len__(self) -> int:
            raise AssertionError("dict subclass __len__ must not be called")

        def __iter__(self):
            self.iterated += 1
            yield "memory/v1/artifacts/chunks/virtual.bin"

        def __getitem__(self, key: str) -> bytes:
            self.looked_up.append(key)
            raise AssertionError("virtual forbidden payload values must not be retrieved")

    class OverreportedMapping(Mapping):
        def __init__(self) -> None:
            self.iterated = 0
            self.looked_up: list[str] = []

        def __len__(self) -> int:
            raise AssertionError("non-dict Mapping __len__ must not be called")

        def __iter__(self):
            self.iterated += 1
            yield "memory/v1/artifacts/chunks/ignored.bin"

        def __getitem__(self, key: str) -> bytes:
            self.looked_up.append(key)
            raise AssertionError("forbidden payload values must not be retrieved")

    port = _candidate_port()
    if record_kind == "knowledge_record":
        _install_candidate_knowledge_schema(port)
        record = _candidate_entity_record(
            "sfra",
            "person",
            "fixture/person/v3-underreported-additional-objects",
            "Synthetic underreported-mapping guard",
        )
        target_type = "entity"
    else:
        taxonomy_sha = _seed_v3_assignment_environment(port)
        record = _v3_assignment_with_taxonomy(taxonomy_sha)
        target_type = "facet_assignment"

    original_head = port.head
    original_commits = port.commits
    if mapping_kind == "custom_mapping":
        additional = UnderreportedMapping()
    elif mapping_kind == "dict_subclass":
        additional = UnderreportedDict({
            "memory/v1/artifacts/chunks/ignored.bin": b"synthetic-payload",
        })
    elif mapping_kind == "dict_subclass_virtual_iterator":
        additional = VirtualKeyDict()
    else:
        additional = OverreportedMapping()

    with pytest.raises(
        MemoryStoreError,
        match=f"{record_kind} records cannot add payload chunk objects",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind=record_kind,
            event_id=f"store-v3-{record_kind}-{mapping_kind}-underreported-additional-objects",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type=target_type,
            additional_objects=additional,
        )

    if mapping_kind in {
        "custom_mapping",
        "dict_subclass_virtual_iterator",
        "custom_mapping_hostile_len",
    }:
        assert additional.iterated == 1
        assert additional.looked_up == []
    assert port.head == original_head
    assert port.commits == original_commits
    assert len(port.snapshots) == 1


def test_v3_rejected_assignment_releases_cardinality_slot_and_preserves_auditable_chain() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.facet_assignment_lineage import (
        FacetAssignmentLineageIndex,
        cardinality_group_key_for_assignment,
    )
    from sfra_memory.facet_engine import filter_candidates_by_facets
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    first = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-14T01:00:00Z",
    )
    first_result = store.append_record_v3(
        **_v3_assignment_args(first, "store-v3-rejected-reopen-first-proposal")
    )

    rejected_at = "2026-12-14T01:01:00Z"
    rejected = dict(first)
    rejected.update({
        "state": "rejected",
        "origin": "reviewer",
        "created_at": rejected_at,
        "supersedes": first["assignment_id"],
        "review": {
            "reviewer": "synthetic-owner",
            "reviewed_at": rejected_at,
            "outcome": "rejected",
        },
    })
    rejected["assignment_id"] = logical_record_id(rejected, "assignment_id")
    rejected_result = store.append_record_v3(
        **_v3_assignment_args(
            rejected,
            "store-v3-rejected-reopen-owner-decision",
            actor_type="user",
            actor_id="synthetic-owner",
        )
    )

    reopened = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.two",
        origin="model",
        created_at="2026-12-14T01:02:00Z",
        supersedes=rejected["assignment_id"],
    )
    reopened_result = store.append_record_v3(
        **_v3_assignment_args(
            reopened,
            "store-v3-rejected-reopen-new-proposal",
            actor_type="assistant",
            actor_id="synthetic-model",
        )
    )

    assert [
        first_result.sequence,
        rejected_result.sequence,
        reopened_result.sequence,
    ] == [1, 2, 3]
    assert port.head == reopened_result.commit_sha

    sidecar = json.loads(
        port.read_file(reopened_result.commit_sha, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
    )
    lineage_root = port.read_file(
        reopened_result.commit_sha,
        sidecar["lineage_root_path"],
    )
    lineage = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        reopened_result.commit_sha,
        lineage_root,
    )
    assert lineage.assignment_event_count == 3
    assert lineage.assignment_id_count == 3
    assert lineage.successor_edge_count == 2
    assert lineage.reviewed_successor_count == 1
    assert lineage.cardinality_group_count == 1
    group_key = cardinality_group_key_for_assignment(first, cardinality_one=True)
    assert group_key is not None
    current = lineage.get_cardinality_representative(group_key)
    assert current is not None
    assert current.sequence == reopened_result.sequence
    assert current.assignment_sha256 == reopened_result.object_sha256

    audit = audit_event_ledger_stream(
        port,
        reopened_result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audit.complete is True
    assert audit.event_count == audit.verified_event_count == 3
    assert audit.facet_assignment_events_verified == 3
    assert audit.facet_assignment_reviews_verified == 1
    assert audit.orphan_facet_assignment_reference_count == 0

    reader = MemoryReader(port)
    head, catalogue = reader._snapshot(reopened_result.commit_sha, allow_v2=True)
    taxonomy = reader._load_current_taxonomy(head, catalogue)
    assignments = reader._candidate_v2_facet_assignments(head, catalogue, taxonomy)
    successors = reader._validated_assignment_successor_ids[head]
    assert len(successors) == 2
    candidate = {"facet_assignments": [assignment for _digest, assignment in assignments]}
    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "artifact.kind", "value": "artifact.kind.one"}],
        states=("proposed",),
        taxonomy=taxonomy,
        validated_successor_assignment_ids=successors,
    ) == []
    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "artifact.kind", "value": "artifact.kind.two"}],
        states=("proposed",),
        taxonomy=taxonomy,
        validated_successor_assignment_ids=successors,
    ) == [candidate]


def test_v3_auditor_reads_long_cardinality_successor_chain_linearly() -> None:
    from collections import Counter

    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    raw_read_file = port.read_file
    store_assignment_paths: set[str] = set()
    store_assignment_reads: Counter[str] = Counter()

    def counted_store_read(commit_sha, path):
        if path in store_assignment_paths:
            store_assignment_reads[path] += 1
        return raw_read_file(commit_sha, path)

    port.read_file = counted_store_read

    assignments = []
    first = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-17T00:00:00Z",
    )
    first_result = store.append_record_v3(
        **_v3_assignment_args(first, "auditor-linear-cardinality-proposal-00")
    )
    assignments.append((first, first_result))
    store_assignment_paths.add(event_payload_object_path(first_result.object_sha256))

    current = first
    proposal_count = 24
    for index in range(proposal_count - 1):
        rejected_at = f"2026-12-17T00:{index * 2 + 1:02d}:00Z"
        rejected = dict(current)
        rejected.update({
            "state": "rejected",
            "origin": "reviewer",
            "created_at": rejected_at,
            "supersedes": current["assignment_id"],
            "review": {
                "reviewer": "synthetic-owner",
                "reviewed_at": rejected_at,
                "outcome": "rejected",
            },
        })
        rejected["assignment_id"] = logical_record_id(rejected, "assignment_id")
        rejected_result = store.append_record_v3(
            **_v3_assignment_args(
                rejected,
                f"auditor-linear-cardinality-rejected-{index:02d}",
                actor_type="user",
                actor_id="synthetic-owner",
            )
        )
        assignments.append((rejected, rejected_result))
        store_assignment_paths.add(event_payload_object_path(rejected_result.object_sha256))

        next_value = (
            "artifact.kind.two"
            if current["value"] == "artifact.kind.one"
            else "artifact.kind.one"
        )
        proposed_at = f"2026-12-17T00:{index * 2 + 2:02d}:00Z"
        successor = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            value=next_value,
            created_at=proposed_at,
            supersedes=rejected["assignment_id"],
        )
        successor_result = store.append_record_v3(
            **_v3_assignment_args(
                successor,
                f"auditor-linear-cardinality-proposal-{index + 1:02d}",
                actor_type="assistant",
                actor_id="synthetic-model",
            )
        )
        assignments.append((successor, successor_result))
        store_assignment_paths.add(event_payload_object_path(successor_result.object_sha256))
        current = successor

    # Store append should resolve the current B+ cardinality leaf, not replay
    # every historical predecessor from the first assignment on each write.
    assert set(store_assignment_reads) <= store_assignment_paths
    assert max(store_assignment_reads.values(), default=0) <= 4
    assert len(store_assignment_reads) <= 4 * len(assignments)

    assignment_paths = {
        event_payload_object_path(result.object_sha256)
        for _assignment, result in assignments
    }
    assert len(assignment_paths) == len(assignments)

    # Model a network-backed GitHub exact-commit reader. Each budgeted exact
    # path resolution consumes the shared invocation GET budget. Count only
    # immutable assignment-object reads so B+ tree/page fan-out cannot hide a
    # quadratic predecessor replay.
    original_read_file = raw_read_file
    assignment_object_reads: list[str] = []
    all_exact_reads: list[str] = []
    invocation_budgets = []

    def budgeted_exact_read(
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget=None,
    ):
        all_exact_reads.append(path)
        if path in assignment_paths:
            assignment_object_reads.append(path)
        tree_get_budget.consume()
        if request_budget is not None:
            if not invocation_budgets or invocation_budgets[0] is not request_budget:
                invocation_budgets.append(request_budget)
            request_budget.consume()
        return original_read_file(commit_sha, path)

    port.network_backed = True
    port.read_file_streaming_with_budget = budgeted_exact_read

    audit = audit_event_ledger_stream(
        port,
        port.head,
        page_size=4,
        max_api_gets=4096,
    )

    assert audit.complete is True
    assert audit.event_count == len(assignments) == audit.verified_event_count
    assert audit.facet_assignment_events_verified == len(assignments)

    reads_by_assignment = Counter(assignment_object_reads)
    assert set(reads_by_assignment) == assignment_paths
    # One read hydrates each event's own payload; at most one additional read
    # resolves it as the immediate predecessor of the next transition. The
    # cardinality validator must reuse the adjacent-object cache and the
    # event-order representative rather than walking all historical successors.
    # Main EventRecord replay reads each payload and its immediate
    # predecessor once. The Auditor then performs four independent bounded
    # lineage-root reconciliation passes; allow one read per pass while still
    # ruling out repeated historical successor-chain walks.
    assert max(reads_by_assignment.values()) <= 5
    assert len(assignment_object_reads) <= 5 * len(assignments)
    assert len(all_exact_reads) < 60 * len(assignments)
    assert len(invocation_budgets) == 1
    assert invocation_budgets[0].used == 2 * len(all_exact_reads)
    assert invocation_budgets[0].used < 120 * len(assignments)
