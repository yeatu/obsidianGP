import hashlib
import json
import sys

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EventLedgerIndexError,
    EventLedgerStreamAuditError,
    _strict_json_object,
    _validated_event_record,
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
from sfra_memory.github_gitdata import MAX_BLOB_BYTES, BranchConflict, GitBlobEntry, GitHubGitDataPort
from sfra_memory.catalogue_index import CatalogueIndexError, CatalogueIndexPair
from sfra_memory.event_ledger_v3_writer_index import EventLedgerV3IndexWriter, EventLedgerV3WriterError
import sfra_memory.event_ledger_v3_store as v3_store_module
from sfra_memory.event_ledger_v3_store import (
    _CanonicalInteractionEntriesError,
    _CanonicalInteractionEntriesProjector,
    _load_v3_writer,
)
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



@pytest.mark.parametrize("read_mode", ["direct", "streaming", "budgeted"])
def test_v3_exact_path_reader_rejects_hostile_bytes_from_all_read_modes(
    read_mode: str,
) -> None:
    class HostileBytes(bytes):
        @property
        def __class__(self):
            raise AssertionError("caller-controlled bytes __class__ must not be read")

        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __bool__(self):
            raise AssertionError("caller-defined __bool__ must not run")

        def decode(self, *args, **kwargs):
            raise AssertionError("caller-defined decode must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined __eq__ must not run")

    port = _candidate_port()
    store = MemoryStore(port)
    hostile = HostileBytes(b"x")
    path = "memory/v1/synthetic/exact-read.json"

    if read_mode == "direct":
        port.read_file_streaming = None
        port.read_file = lambda _commit_sha, _path: hostile
        with pytest.raises(
            MemoryStoreError,
            match="candidate v3 exact-path read did not return exact bytes",
        ):
            store._read_exact_candidate_file(HEAD_1, path)
    elif read_mode == "streaming":
        port.read_file_streaming = lambda _commit_sha, _path: hostile
        with pytest.raises(
            MemoryStoreError,
            match="candidate v3 exact-path read did not return exact bytes",
        ):
            store._read_exact_candidate_file(HEAD_1, path)
    else:
        port.network_backed = True

        def hostile_budgeted_reader(
            _commit_sha,
            _path,
            *,
            tree_get_budget,
            request_budget,
        ):
            tree_get_budget.consume()
            request_budget.consume()
            return hostile

        port.read_file_streaming_with_budget = hostile_budgeted_reader
        with store._candidate_v3_read_budget():
            with pytest.raises(
                MemoryStoreError,
                match="candidate v3 exact-path read did not return exact bytes",
            ):
                store._read_exact_candidate_file(HEAD_1, path)


def test_memory_store_json_object_rejects_bytes_subclasses_before_hooks() -> None:
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("bytes subclass truthiness must not run")

        def __len__(self):
            raise AssertionError("bytes subclass length must not run")

        def decode(self, *args, **kwargs):
            raise AssertionError("bytes subclass decode must not run")

    with pytest.raises(MemoryStoreError):
        MemoryStore._json_object(
            HostileBytes(b'{"value":1}'),
            "synthetic Store object",
        )


def test_event_ledger_strict_json_parser_enforces_stable_bounds() -> None:
    previous_digit_limit = sys.get_int_max_str_digits()
    try:
        # The parser's 4,300-digit contract must not depend on CPython's
        # process-wide safety setting.
        sys.set_int_max_str_digits(0)
        accepted_integer = b'{"value":' + b"9" * 4300 + b"}"
        parsed = _strict_json_object(accepted_integer, "synthetic event")
        assert parsed["value"] == int("9" * 4300)

        for digit_count in (4301, 5000):
            oversized_integer = b'{"value":' + b"9" * digit_count + b"}"
            with pytest.raises(EventLedgerIndexError, match="exceeds parser bounds"):
                _strict_json_object(oversized_integer, "synthetic event")
    finally:
        sys.set_int_max_str_digits(previous_digit_limit)

    depth_64 = b'{"value":' + b"[" * 63 + b"0" + b"]" * 63 + b"}"
    depth_65 = b'{"value":' + b"[" * 64 + b"0" + b"]" * 64 + b"}"
    assert isinstance(_strict_json_object(depth_64, "synthetic event"), dict)
    with pytest.raises(EventLedgerIndexError, match="exceeds parser bounds"):
        _strict_json_object(depth_65, "synthetic event")

    string_with_delimiters = canonical_json_bytes({
        "value": "[" * 100 + ' escaped quote: " and braces: ' + "{" * 100
    })
    assert _strict_json_object(string_with_delimiters, "synthetic event") == {
        "value": "[" * 100 + ' escaped quote: " and braces: ' + "{" * 100
    }


def test_event_ledger_rejects_bytes_subclasses_before_user_hooks() -> None:
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("bytes subclass truthiness must not run")

        def __len__(self):
            raise AssertionError("bytes subclass length must not run")

        def decode(self, *args, **kwargs):
            raise AssertionError("bytes subclass decoder must not run")

    raw = HostileBytes(b"{}")
    with pytest.raises(EventLedgerIndexError):
        _strict_json_object(raw, "synthetic event")
    with pytest.raises(EventLedgerIndexError):
        _validated_event_record(raw)


def test_store_and_v3_projector_reject_bytes_subclasses_before_user_hooks() -> None:
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("bytes subclass truthiness must not run")

        def __len__(self):
            raise AssertionError("bytes subclass length must not run")

        def decode(self, *args, **kwargs):
            raise AssertionError("bytes subclass decode must not run")

    raw = HostileBytes(b"{}")
    with pytest.raises(MemoryStoreError):
        MemoryStore._json_object(raw, "synthetic Store object")

    projector = _CanonicalInteractionEntriesProjector()
    with pytest.raises(_CanonicalInteractionEntriesError):
        projector.feed(raw)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b'{"value":NaN}', id="nan"),
        pytest.param(b'{"value":Infinity}', id="positive-infinity"),
        pytest.param(b'{"value":-Infinity}', id="negative-infinity"),
        pytest.param(b'{"value":1e10000}', id="float-overflow"),
        pytest.param(b'{"value":1,"value":2}', id="duplicate-key"),
    ],
)
def test_event_ledger_strict_json_parser_rejects_non_json_values(raw: bytes) -> None:
    with pytest.raises(EventLedgerIndexError):
        _strict_json_object(raw, "synthetic event")


def _candidate_port(port=None):
    candidate = make_v2_fake_port(port)

    # The shared legacy FakeGitDataPort schema only declares entries as an
    # array. Candidate V3 transcript validation needs the exact item contract
    # from the same immutable snapshot, so enrich this V3-only fixture schema.
    schema_path = "memory/v1/schemas/interaction-record.schema.json"
    schema_raw = candidate.read_file(candidate.head, schema_path)
    assert schema_raw is not None
    interaction_schema = json.loads(schema_raw)
    interaction_schema["properties"]["entries"] = {
        "type": "array",
        "items": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "entry_id",
                "entry_type",
                "created_at",
                "content",
            ],
            "properties": {
                "entry_id": {"type": "string"},
                "entry_type": {
                    "enum": [
                        "message",
                        "summary",
                        "decision",
                        "open_question",
                        "intent",
                        "constraint",
                        "correction",
                        "tool_event",
                        "attachment_ref",
                    ]
                },
                "created_at": {"type": "string", "format": "date-time"},
                "speaker_id": {"type": ["string", "null"]},
                "content": {"type": "string"},
                "content_format": {
                    "enum": ["plain_text", "markdown", "json", "reference"]
                },
                "reply_to": {"type": ["string", "null"]},
                "attachments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["media_type", "reference"],
                        "properties": {
                            "media_type": {"type": "string"},
                            "reference": {"type": "string"},
                            "sha256": {
                                "type": ["string", "null"],
                                "pattern": "^sha256:[0-9a-f]{64}$",
                            },
                            "byte_size": {
                                "type": ["integer", "null"],
                                "minimum": 0,
                            },
                        },
                    },
                },
                "tags": {"type": "array", "items": {"type": "string"}},
            },
        },
    }
    candidate.snapshots[candidate.head][schema_path] = canonical_json_bytes(
        interaction_schema
    )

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
            yield GitBlobEntry(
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
    record = sample_interaction()
    record["entries"] = [dict(entry) for entry in entries]
    entries_bytes = canonical_json_bytes(record["entries"])
    split = max(1, len(entries_bytes) // 2)
    chunks = (entries_bytes[:split], entries_bytes[split:])
    parts = []
    additional = {}
    for chunk in chunks:
        if not chunk:
            continue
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
        sha256=content_digest(entries_bytes),
        byte_size=len(entries_bytes),
        parts=parts,
        expected_media_type="application/vnd.sfra.interaction-entries+json",
    )
    return record, additional


@pytest.mark.parametrize(
    "entry_type",
    [
        "message",
        "summary",
        "decision",
        "open_question",
        "intent",
        "constraint",
        "correction",
        "tool_event",
        "attachment_ref",
    ],
)
def test_v3_store_accepts_chunked_interaction_entry_kinds_from_persisted_v1_schema(
    entry_type: str,
) -> None:
    entry = {
        "entry_id": f"entry-{entry_type}",
        "entry_type": entry_type,
        "created_at": "2026-12-10T00:00:00Z",
        "content": f"valid persisted V1 {entry_type} entry",
    }
    record, additional = _chunked_interaction_from_entries([entry])
    port = _candidate_port()

    result = MemoryStore(port).append_record_v3(
        **_append_args(
            f"store-v3-schema-accept-{entry_type}",
            record,
            additional,
        )
    )

    assert result.sequence == 1
    assert port.commits == 1


def test_v3_store_accepts_optional_interaction_entry_fields_and_nested_attachments() -> None:
    entry = {
        "entry_id": "entry-attachment-ref",
        "entry_type": "attachment_ref",
        "created_at": "2026-12-10T00:00:00Z",
        "content": "reference to an attached file",
        "speaker_id": None,
        "content_format": "reference",
        "reply_to": "entry-parent",
        "attachments": [
            {
                "media_type": "application/pdf",
                "reference": "attachments/document.pdf",
                "sha256": "sha256:" + "a" * 64,
                "byte_size": 0,
            }
        ],
        "tags": ["source", "document"],
    }
    record, additional = _chunked_interaction_from_entries([entry])
    port = _candidate_port()

    result = MemoryStore(port).append_record_v3(
        **_append_args(
            "store-v3-schema-accept-optional-entry-fields",
            record,
            additional,
        )
    )

    assert result.sequence == 1
    assert port.commits == 1


def test_v3_store_rejects_unknown_nested_attachment_property_before_commit() -> None:
    entry = {
        "entry_id": "entry-invalid-attachment",
        "entry_type": "attachment_ref",
        "created_at": "2026-12-10T00:00:00Z",
        "content": "attachment with an unknown field",
        "attachments": [
            {
                "media_type": "application/pdf",
                "reference": "attachments/document.pdf",
                "unrecognized_field": "must be rejected",
            }
        ],
    }
    record, additional = _chunked_interaction_from_entries([entry])
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="chunked interaction transcript entry does not satisfy the exact-commit interaction schema",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "store-v3-schema-reject-nested-attachment-property",
                record,
                additional,
            )
        )

    assert port.head == original_head
    assert port.commits == 0


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param(
            {
                "entry_type": "message",
                "created_at": "2026-12-10T00:00:00Z",
                "speaker_id": "owner",
                "content": "required entry_id is absent",
                "content_format": "plain_text",
            },
            id="missing-required-entry-id",
        ),
        pytest.param(
            {
                "entry_id": "invalid-enum",
                "entry_type": "not-an-entry-type",
                "created_at": "2026-12-10T00:00:00Z",
                "speaker_id": "owner",
                "content": "invalid entry type",
                "content_format": "plain_text",
            },
            id="unsupported-entry-type",
        ),
        pytest.param(
            {
                "entry_id": "extra-property",
                "entry_type": "message",
                "created_at": "2026-12-10T00:00:00Z",
                "speaker_id": "owner",
                "content": "extra property is forbidden",
                "content_format": "plain_text",
                "unrecognized_field": True,
            },
            id="additional-property",
        ),
    ],
)
def test_v3_store_rejects_chunked_interaction_entries_that_violate_exact_schema_before_commit(
    entry,
) -> None:
    record, additional = _chunked_interaction_from_entries([entry])
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="chunked interaction transcript entry does not satisfy the exact-commit interaction schema",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "store-v3-schema-reject-"
                + content_digest(canonical_json_bytes(entry)).split(":", 1)[1][:12],
                record,
                additional,
            )
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_store_does_not_schema_project_chunk_before_manifest_sha_verification(
    monkeypatch,
) -> None:
    import sfra_memory.event_ledger_v3_store as v3_module

    record, additional = _chunked_interaction()
    port = _candidate_port()
    original_head = port.head
    observed_chunks = []
    original_projector = v3_module._CanonicalInteractionEntriesProjector

    class ObservedProjector(original_projector):
        def feed(self, chunk: bytes) -> None:
            observed_chunks.append(chunk)
            super().feed(chunk)

    monkeypatch.setattr(
        v3_module,
        "_CanonicalInteractionEntriesProjector",
        ObservedProjector,
    )
    first_path = next(iter(additional))
    additional[first_path] = additional[first_path] + b"tampered"

    with pytest.raises(MemoryStoreError):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "store-v3-unverified-part-not-projected",
                record,
                additional,
            )
        )

    assert observed_chunks == []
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
    assert port.trusted_commit_publications == 1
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

        def commit_files(
            self,
            updates,
            *,
            expected_head,
            message,
            branch=BRANCH,
            require_trusted_memory_commit=False,
            request_budget=None,
            tree_get_budget=None,
            remove_paths=(),
        ):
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
                require_trusted_memory_commit=require_trusted_memory_commit,
                request_budget=request_budget,
                tree_get_budget=tree_get_budget,
                remove_paths=remove_paths,
            )

    port = _candidate_port(AdvanceHeadOncePort())
    record, chunks = _chunked_interaction()
    result = MemoryStore(port).append_record_v3(
        **_append_args("store-v3-race-retry", record, chunks)
    )

    assert result.sequence == 1
    assert len(port.snapshots) == 3
    assert port.commit_expected_heads == [HEAD_1, "0" * 39 + "1"]
    assert port.trusted_commit_publications == 1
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
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("bytes subclass length override must not be invoked")

        def __bool__(self):
            raise AssertionError("bytes subclass truthiness override must not be invoked")

        def __getitem__(self, index):
            raise AssertionError("bytes subclass indexing override must not be invoked")

        def __iter__(self):
            raise AssertionError("bytes subclass iterator must not be invoked")

        def __bytes__(self):
            raise AssertionError("bytes subclass conversion override must not be invoked")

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
        additional[path] = HostileBytes(chunk)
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


def test_v3_store_does_not_dispatch_spoofable_port_class_attribute() -> None:
    candidate = _candidate_port()

    class HostileClassProxy:
        def __init__(self, wrapped):
            self._wrapped = wrapped

        @property
        def __class__(self):
            raise AssertionError("caller-controlled port __class__ must not be inspected")

        def __getattr__(self, name):
            return getattr(self._wrapped, name)

    port = HostileClassProxy(candidate)
    # Static opt-in is explicit on the proxy; its delegated __class__ hook is
    # still never inspected by the writer.
    port.candidate_v3_write_enabled = True
    record, chunks = _chunked_interaction()
    result = MemoryStore(port).append_record_v3(
        **_append_args("store-v3-hostile-class-proxy", record, chunks)
    )

    assert result.sequence == 1
    assert result.commit_sha == candidate.head
    assert len(candidate.snapshots) == 2


def test_v3_store_rejects_descriptor_backed_synthetic_opt_in_before_adapter_io() -> None:
    class DescriptorOptInNetworkPort:
        network_backed = True

        def __init__(self) -> None:
            self.opt_in_gets = 0
            self.branch_head_reads = 0
            self.exact_reads = 0

        @property
        def candidate_v3_write_enabled(self):
            self.opt_in_gets += 1
            return True

        def branch_head_with_budget(self, _branch, *, request_budget):
            self.branch_head_reads += 1
            request_budget.consume()
            return HEAD_1

        def read_file_streaming_with_budget(
            self,
            _commit_sha,
            _path,
            *,
            tree_get_budget,
            request_budget,
        ):
            self.exact_reads += 1
            tree_get_budget.consume()
            return None

    port = DescriptorOptInNetworkPort()
    record, chunks = _chunked_interaction()

    with pytest.raises(
        MemoryStoreError,
        match="candidate v3 Store writes are disabled.*explicit synthetic candidate capability",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args("store-v3-descriptor-opt-in-rejected", record, chunks)
        )

    assert port.opt_in_gets == 0
    assert port.branch_head_reads == 0
    assert port.exact_reads == 0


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
        pytest.param(b'[{"entry_id":"turn-1","entry_type":"decision","created_at":"2026-12-09T12:00:00Z","speaker_id":"owner","content":"synthetic decision","content_format":"plain_text"},]', id="trailing-comma"),
        pytest.param(b'[{"entry_id":"turn-1","entry_type":"decision","created_at":"2026-12-09T12:00:00Z","speaker_id":"owner","content":"synthetic decision","content_format":"plain_text"}]trailing', id="trailing-data"),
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
        match="chunked interaction transcript (is not canonical JSON entries|entry does not satisfy the exact-commit interaction schema)",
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

    from sfra_memory.event_ledger_v3_store import _prepare_payload

    read_port = ExactReadPort()
    store = SimpleNamespace(
        port=read_port,
        _read_exact_candidate_file=read_port.read_file_streaming,
    )
    from jsonschema import Draft202012Validator

    entry_schema = {
        "type": "object",
        "required": ["entry_id", "entry_type", "created_at", "content"],
        "properties": {
            "entry_id": {"type": "string"},
            "entry_type": {"enum": [
                "message", "summary", "decision", "open_question", "intent",
                "constraint", "correction", "tool_event", "attachment_ref",
            ]},
            "created_at": {"type": "string"},
            "speaker_id": {"type": ["string", "null"]},
            "content": {"type": "string"},
            "content_format": {"enum": ["plain_text", "markdown", "json", "reference"]},
            "reply_to": {"type": ["string", "null"]},
            "attachments": {"type": "array", "items": {"type": "object"}},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "additionalProperties": False,
    }
    record_validator = Draft202012Validator({
        "type": "object",
        "properties": {"entries": {"type": "array", "items": entry_schema}},
    })
    prepared = _prepare_payload(
        store,
        HEAD_1,
        IndexedWriter(),
        "interaction_record",
        record,
        None,
        record_schema_validator=record_validator,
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


def test_v3_high_level_interaction_bounds_nested_mapping_before_value_lookup(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_ITEMS", 22)

    class GuardedMapping(Mapping):
        def __init__(self) -> None:
            self.reads: list[str] = []

        def __iter__(self):
            yield from ("k0", "k1", "k2", "k3", "k4")

        def __len__(self) -> int:
            return 5

        def __getitem__(self, key: str):
            self.reads.append(key)
            return "synthetic"

    nested = GuardedMapping()
    interaction = sample_interaction(content="")
    interaction["entries"][0]["metadata"] = nested
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="cannot be canonically serialized within the configured bounds",
    ):
        MemoryStore(port).append_interaction_record_v3(
            interaction,
            event_id="bounded-nested-mapping-v3",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert nested.reads == ["k0", "k1", "k2"]
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1



def test_v3_interaction_snapshots_list_and_dict_subclasses_without_overrides() -> None:
    class HostileEntry(dict):
        def __iter__(self):
            raise AssertionError("dict subclass iterator must not be invoked")

        def __len__(self):
            raise AssertionError("dict subclass length override must not be invoked")

        def items(self):
            raise AssertionError("dict subclass items override must not be invoked")

    class HostileEntries(list):
        def __iter__(self):
            raise AssertionError("list subclass iterator must not be invoked")

        def __len__(self):
            raise AssertionError("list subclass length override must not be invoked")

        def __getitem__(self, index):
            raise AssertionError("list subclass item override must not be invoked")

    interaction = sample_interaction(content="bounded subclass snapshot")
    expected = dict(interaction["entries"][0])
    interaction["entries"] = HostileEntries([HostileEntry(expected)])
    port = _candidate_port()

    result = MemoryStore(port).append_interaction_record_v3(
        interaction,
        event_id="interaction-container-subclass-v3",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=interaction["created_at"],
    )

    stored = json.loads(port.snapshots[result.commit_sha][result.object_path])
    assert stored["entries"] == [expected]
    assert port.commits == 1


def test_v3_direct_record_append_bounds_custom_mapping_before_lookup(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_MAPPING_ITEMS", 3)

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

    with pytest.raises(MemoryStoreError, match="record exceeds the configured object member-count limit"):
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


def test_v3_direct_append_bounds_caller_controlled_additional_object_mapping(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_MAPPING_ITEMS", 3)
    record, _valid_chunks = _chunked_interaction()
    paths = [f"memory/v1/interactions/chunks/{index:064x}.bin" for index in range(4)]
    payload = b"synthetic-payload"

    class OversizedAdditionalObjects(Mapping):
        def __init__(self) -> None:
            self.iterated_paths: list[str] = []
            self.read_paths: list[str] = []

        def __iter__(self):
            for path in paths:
                self.iterated_paths.append(path)
                yield path

        def __len__(self) -> int:
            return 1

        def __getitem__(self, path: str) -> bytes:
            self.read_paths.append(path)
            return payload

    additional = OversizedAdditionalObjects()
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(MemoryStoreError, match="additional objects exceeds the configured object member-count limit"):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id="store-v3-additional-objects-mapping-bound",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="interaction",
            additional_objects=additional,
        )

    assert additional.iterated_paths == paths[:4]
    assert additional.read_paths == paths[:3]
    assert port.head == original_head
    assert port.commits == 0


def test_v3_direct_append_uses_builtin_key_for_string_subclass_additional_path() -> None:
    from collections.abc import Mapping

    class HostilePath(str):
        def __hash__(self):
            raise AssertionError("path subclass hash override must not run")

        def __eq__(self, other):
            raise AssertionError("path subclass equality override must not run")

        def __ne__(self, other):
            raise AssertionError("path subclass inequality override must not run")

    record, valid_chunks = _chunked_interaction()
    builtin_payloads = dict(valid_chunks)
    paths = list(builtin_payloads)

    class HostileAdditionalObjects(Mapping):
        def __init__(self) -> None:
            self.paths = [HostilePath(path) for path in paths]
            self.lookups = []

        def __iter__(self):
            yield from self.paths

        def __len__(self) -> int:
            return len(self.paths)

        def __getitem__(self, key):
            assert type(key) is str, "V3 lookup must receive a builtin canonical path"
            assert key in builtin_payloads
            self.lookups.append(key)
            return builtin_payloads[key]

    additional = HostileAdditionalObjects()
    port = _candidate_port()
    original_head = port.head

    appended = MemoryStore(port).append_record_v3(
        record,
        record_kind="interaction_record",
        event_id="store-v3-canonical-string-subclass-additional-path",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=record["created_at"],
        target_type="interaction",
        additional_objects=additional,
    )

    assert additional.lookups == paths
    assert all(type(key) is str for key in additional.lookups)
    assert port.head == appended.commit_sha
    assert port.head != original_head
    assert all(
        port.read_file(appended.commit_sha, path) == payload
        for path, payload in builtin_payloads.items()
    )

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


def test_v3_artifact_helper_bounds_nested_metadata_before_value_lookup(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_ITEMS", 17)

    class GuardedMapping(Mapping):
        def __init__(self) -> None:
            self.reads: list[str] = []

        def __iter__(self):
            yield from ("media_type", "k0", "k1", "k2", "k3")

        def __len__(self) -> int:
            return 5

        def __getitem__(self, key: str):
            self.reads.append(key)
            return "application/octet-stream" if key == "media_type" else "synthetic"

    metadata = GuardedMapping()
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-09T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": metadata,
    }
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(ValueError, match="configured JSON item-count limit"):
        MemoryStore(port).append_artifact_payload_v3(
            artifact,
            b"synthetic-payload",
            event_id="bounded-artifact-metadata-v3",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=artifact["created_at"],
        )

    assert metadata.reads == ["media_type", "k0", "k1"]
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v3_b1_context_pack_preserves_exact_source_node_bindings_and_payload() -> None:
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    store = MemoryStore(port)
    source_commit = "a" * 40
    snapshot_id = "sha256:" + "d" * 64
    node_refs = [
        {
            "node_id": "node:project/identity",
            "content_hash": "sha256:" + "e" * 64,
            "role": "included",
        },
        {
            "node_id": "node:project/architecture",
            "content_hash": "sha256:" + "f" * 64,
            "role": "included",
        },
    ]
    payload = canonical_json_bytes({
        "format": "sfra.context-pack.v1",
        "snapshot_id": snapshot_id,
        "nodes": node_refs,
        "selection_policy": "explicit-node-bindings",
    })
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-22T13:15:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": source_commit,
            "scope": "synthetic-b1-context/",
            "snapshot_id": snapshot_id,
        },
        "producer": {
            "component": "B1",
            "version": "1.0.0",
            "schema_version": 1,
        },
        "payload": {"media_type": "application/vnd.sfra.context-pack+json"},
        "node_refs": node_refs,
    }

    appended = store.append_artifact_payload_v3(
        artifact,
        payload,
        event_id="v3-b1-context-pack-exact-node-bindings",
        actor_type="system",
        actor_id="synthetic-b1",
        created_at=artifact["created_at"],
    )

    snapshot = port.snapshots[appended.commit_sha]
    persisted = json.loads(snapshot[appended.object_path])
    assert persisted["artifact_kind"] == "b1_context_pack"
    assert persisted["source_binding"]["snapshot_id"] == snapshot_id
    assert persisted["node_refs"] == node_refs
    assert persisted["payload"]["sha256"] == content_digest(payload)

    matches = MemoryReader(port).query_artifacts(
        artifact_kind="b1_context_pack",
        source_commit_sha=source_commit,
        source_repository="yeatu/obsidianGP",
        source_branch="main",
        source_scope="synthetic-b1-context/",
        snapshot_id=snapshot_id,
        producer_component="B1",
        producer_version="1.0.0",
        node_id="node:project/architecture",
        node_content_hash="sha256:" + "f" * 64,
        node_role="included",
        commit_sha=appended.commit_sha,
    )
    assert len(matches) == 1
    assert matches[0]["object_sha256"] == appended.object_sha256
    assert matches[0]["record"]["node_refs"] == node_refs
    assert MemoryReader(port).load_artifact_payload(
        appended.object_sha256,
        commit_sha=appended.commit_sha,
    ) == payload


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

    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("bytes subclass length override must not be invoked")

        def __bool__(self):
            raise AssertionError("bytes subclass truthiness override must not be invoked")

        def __getitem__(self, index):
            raise AssertionError("bytes subclass indexing override must not be invoked")

        def __iter__(self):
            raise AssertionError("bytes subclass iterator must not be invoked")

        def __bytes__(self):
            raise AssertionError("bytes subclass conversion override must not be invoked")

    # Repeated-byte payloads prove that the high-level builder creates unique
    # digest/length parts without relying on random or compressible fixture data.
    expected_artifact_payload = b"x" * 1_000_000
    artifact_payload = HostileBytes(expected_artifact_payload)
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
    ) == expected_artifact_payload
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


def test_v3_direct_append_rejects_nested_builtin_graph_mutation_before_commit() -> None:
    from collections.abc import Mapping

    port = _candidate_port()
    record, chunks = _chunked_interaction()
    nested = {"state": "original"}

    class MutatingMapping(Mapping):
        def __len__(self):
            return 1

        def __iter__(self):
            yield "trigger"

        def __getitem__(self, key):
            nested["state"] = "changed"
            return "nested value"

    record["untrusted_metadata"] = [MutatingMapping(), nested]
    original_head = port.head
    original_commits = port.commits
    original_snapshots = len(port.snapshots)

    with pytest.raises(
        MemoryStoreError,
        match="record mapping changed during JSON normalization",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "store-v3-nested-builtin-graph-mutation",
                record,
                chunks,
            )
        )

    assert port.head == original_head
    assert port.commits == original_commits
    assert len(port.snapshots) == original_snapshots


@pytest.mark.parametrize("container_kind", ["mapping", "list"])
def test_v3_direct_record_append_rejects_torn_nested_json_container_snapshots(
    container_kind: str,
) -> None:
    from collections.abc import Mapping

    if container_kind == "mapping":
        parent: dict[str, object] = {"already_read": "before"}

        class Mutator(Mapping):
            def __iter__(self):
                yield "nested"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                parent["already_read"] = "after"
                return "value"

        parent["mutator"] = Mutator()
        expected_message = "record mapping changed during JSON normalization"
    else:
        parent_list: list[object] = ["before"]

        class Mutator(Mapping):
            def __iter__(self):
                yield "nested"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                parent_list[0] = "after"
                return "value"

        parent_list.append(Mutator())
        parent = {"items": parent_list}
        expected_message = "record array changed size or contents during JSON normalization"

    record = sample_interaction(content="bounded torn-snapshot regression")
    record["untrusted_metadata"] = parent
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(MemoryStoreError, match=expected_message):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id=f"store-v3-torn-json-snapshot-{container_kind}",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize("container_kind", ["mapping", "list"])
def test_v3_direct_record_append_rejects_in_place_mutation_of_previously_copied_containers(
    container_kind: str,
) -> None:
    from collections.abc import Mapping

    if container_kind == "mapping":
        earlier: dict[str, object] = {"already_read": "before"}

        class Mutator(Mapping):
            def __iter__(self):
                yield "nested"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                earlier["already_read"] = "after"
                return "value"

        expected_message = "record mapping changed during JSON normalization"
    else:
        earlier_list: list[object] = ["before"]

        class Mutator(Mapping):
            def __iter__(self):
                yield "nested"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                earlier_list[0] = "after"
                return "value"

        earlier = earlier_list
        expected_message = "record array changed size or contents during JSON normalization"

    record = sample_interaction(content="bounded in-place torn-snapshot regression")
    record["untrusted_metadata"] = {
        "previously_copied": earlier,
        "later_callback": Mutator(),
    }
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(MemoryStoreError, match=expected_message):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id=f"store-v3-in-place-json-snapshot-{container_kind}",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize("container_kind", ["mapping", "list"])
def test_v3_direct_record_append_rejects_deep_mutation_of_revisited_json_containers(
    container_kind: str,
) -> None:
    from collections.abc import Mapping

    if container_kind == "mapping":
        shared: dict[str, object] = {"value": "before"}

        class Mutator(Mapping):
            def __iter__(self):
                yield "trigger"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                shared["value"] = "after"
                return "mutation completed"

        expected_message = "record mapping changed during JSON normalization"
    else:
        shared_list: list[object] = ["before"]

        class Mutator(Mapping):
            def __iter__(self):
                yield "trigger"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                shared_list[0] = "after"
                return "mutation completed"

        expected_message = "record array changed size or contents during JSON normalization"

    parent = {
        "first": shared if container_kind == "mapping" else shared_list,
        "mutator": Mutator(),
        "second": shared if container_kind == "mapping" else shared_list,
    }
    record = sample_interaction(content="deep torn JSON snapshot regression")
    record["untrusted_metadata"] = parent
    port = _candidate_port()
    original_head = port.head

    with pytest.raises(MemoryStoreError, match=expected_message):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id=f"store-v3-deep-torn-json-snapshot-{container_kind}",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1



# Candidate-only V3 Knowledge and facet-assignment writer regressions.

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


def _enable_v3_typed_registry_targets(port) -> str:
    """Extend the isolated V3 fixture with exact Entity/Relation assignment facets."""
    snapshot = port.snapshots[port.head]
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(snapshot[taxonomy_path])
    template = taxonomy["facets"][0]
    for facet_id, label, definition, target_type, value_id, value_label in (
        (
            "entity.kind",
            "Entity kind",
            "Synthetic Entity classification.",
            "entity",
            "entity.kind.person",
            "Person",
        ),
        (
            "relation.kind",
            "Relation kind",
            "Synthetic Relation classification.",
            "relation",
            "relation.kind.supports",
            "Supports",
        ),
    ):
        facet = dict(template)
        facet.update({
            "facet_id": facet_id,
            "parent_id": None,
            "label": label,
            "definition": definition,
            "values": [{"value_id": value_id, "label": value_label}],
            "applies_to": [target_type],
            "cardinality": "one",
        })
        taxonomy["facets"].append(facet)

    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_raw)
    snapshot[taxonomy_path] = taxonomy_raw
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(snapshot[catalogue_path])
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    snapshot[catalogue_path] = canonical_json_bytes(catalogue)

    assignment_schema_path = "memory/v1/schemas/facet-assignment.schema.json"
    assignment_schema = json.loads(snapshot[assignment_schema_path])
    assignment_schema["properties"]["target"]["properties"]["target_type"] = {
        "enum": ["artifact", "entity", "relation"]
    }
    snapshot[assignment_schema_path] = canonical_json_bytes(assignment_schema)
    return taxonomy_sha


def test_v3_event_text_fields_share_one_serialized_blob_budget_before_branch_reads() -> None:
    port = _candidate_port()
    branch_head_calls = []

    def unexpected_branch_head(branch=BRANCH):
        branch_head_calls.append(branch)
        raise AssertionError("aggregate EventRecord text budget must fail before branch reads")

    port.branch_head = unexpected_branch_head
    # Each string fits by itself. Together they exceed the single EventRecord
    # byte budget after JSON quotes and fixed-envelope reserve are accounted for.
    per_field = (MAX_BLOB_BYTES - 1024) // 2
    oversized_pair = "a" * per_field
    with pytest.raises(
        ValueError,
        match="candidate v3 EventRecord text fields exceed the configured size budget",
    ):
        MemoryStore(port).append_record_v3(
            {},
            record_kind="interaction_record",
            event_id="aggregate-event-text-preflight",
            actor_type="user",
            actor_id=oversized_pair,
            created_at="2026-12-11T12:00:00Z",
            target_type=oversized_pair,
        )

    assert branch_head_calls == []
    assert port.commits == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("actor_id", "x" * MAX_BLOB_BYTES, id="actor-ascii-limit"),
        pytest.param("actor_id", "é" * (MAX_BLOB_BYTES // 2), id="actor-utf8-limit"),
        pytest.param("actor_id", chr(1) * (MAX_BLOB_BYTES // 6), id="actor-json-escape-limit"),
        pytest.param("actor_id", chr(0xD800), id="actor-unpaired-surrogate"),
        pytest.param("target_type", "x" * MAX_BLOB_BYTES, id="target-ascii-limit"),
        pytest.param("target_type", chr(1) * (MAX_BLOB_BYTES // 6), id="target-json-escape-limit"),
        pytest.param("created_at", "2" * MAX_BLOB_BYTES, id="timestamp-ascii-limit"),
    ],
)
def test_v3_event_text_fields_are_bounded_before_record_or_branch_reads(
    field: str,
    value: str,
) -> None:
    port = _candidate_port()
    branch_head_calls = []

    def unexpected_branch_head(branch=BRANCH):
        branch_head_calls.append(branch)
        raise AssertionError("oversized EventRecord text must fail before branch reads")

    port.branch_head = unexpected_branch_head
    kwargs = {
        "record": {},
        "record_kind": "interaction_record",
        "event_id": "bounded-event-text-preflight",
        "actor_type": "user",
        "actor_id": "synthetic-owner",
        "created_at": "2026-12-11T12:00:00Z",
        "target_type": "interaction",
    }
    kwargs[field] = value

    with pytest.raises(
        ValueError,
        match="candidate v3 EventRecord text fields exceed the configured size budget",
    ):
        MemoryStore(port).append_record_v3(**kwargs)

    assert branch_head_calls == []
    assert port.commits == 0
    assert len(port.snapshots) == 1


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


class _HostileAdditionalObjects(dict):
    def __bool__(self):
        raise AssertionError("caller-controlled additional_objects truthiness must not run")


@pytest.mark.parametrize("record_kind", ["knowledge_record", "facet_assignment"])
def test_v3_knowledge_and_assignment_preflight_additional_objects_without_truthiness(
    record_kind: str,
) -> None:
    port = _candidate_port()
    store = MemoryStore(port)
    if record_kind == "knowledge_record":
        _install_candidate_knowledge_schema(port)
        record = _candidate_entity_record(
            "sfra",
            "person",
            "fixture/person/no-additional-objects-preflight",
            "Synthetic no-chunk Knowledge",
        )
        kwargs = {
            "record": record,
            "record_kind": "knowledge_record",
            "event_id": "store-v3-knowledge-no-chunk-preflight",
            "actor_type": "system",
            "actor_id": "synthetic-v3-test",
            "created_at": record["created_at"],
            "target_type": "entity",
        }
    else:
        taxonomy_sha = _seed_v3_assignment_environment(port)
        assignment = _v3_assignment_with_taxonomy(taxonomy_sha)
        kwargs = _v3_assignment_args(
            assignment,
            "store-v3-assignment-no-chunk-preflight",
        )

    branch_head_calls = []

    def unexpected_branch_head(branch=BRANCH):
        branch_head_calls.append(branch)
        raise AssertionError(
            "forbidden payload objects must be rejected before any branch read"
        )

    port.branch_head = unexpected_branch_head

    with pytest.raises(
        MemoryStoreError,
        match=f"{record_kind} records cannot add payload chunk objects",
    ):
        store.append_record_v3(
            **kwargs,
            additional_objects=_HostileAdditionalObjects(
                {"payloads/forbidden.bin": b"synthetic"}
            ),
        )

    assert branch_head_calls == []
    assert port.commits == 0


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



def test_v3_store_rejects_non_empty_legacy_event_head_before_bootstrap() -> None:
    port = _candidate_port()
    original_head = port.head
    legacy_event_sha = content_digest(b"synthetic prior legacy event")
    port.snapshots[original_head]["memory/v1/ledger/HEAD.json"] = canonical_json_bytes({
        "format": "sfra.memory.event-head.v1",
        "schema_version": 1,
        "sequence": 1,
        "event_id": "legacy-prior-event",
        "event_sha256": legacy_event_sha,
        "previous_event_sha256": None,
    })

    with pytest.raises(
        MemoryStoreError,
        match="candidate v3 EventLedger append requires the exact pinned legacy V1 event head to remain empty",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "v3-non-empty-legacy-head-refused",
                sample_interaction("must not migrate populated legacy history"),
            )
        )

    assert port.head == original_head
    assert port.commits == 0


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



def test_v3_store_round_trips_typed_entity_and_relation_assignments() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    _install_candidate_knowledge_schema(port)
    taxonomy_sha = _seed_v3_assignment_environment(port)
    taxonomy_sha = _enable_v3_typed_registry_targets(port)
    store = MemoryStore(port)

    def append_knowledge(record, event_id, record_kind):
        return store.append_record_v3(
            record=record,
            record_kind="knowledge_record",
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-v3-registry-test",
            created_at=record["created_at"],
            target_type=record_kind,
        )

    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/typed-assignment-source",
        "Synthetic typed assignment source",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/typed-assignment-target",
        "Synthetic typed assignment target",
    )
    entity_a_result = append_knowledge(
        entity_a,
        "store-v3-typed-target-entity-a",
        "entity",
    )
    entity_b_result = append_knowledge(
        entity_b,
        "store-v3-typed-target-entity-b",
        "entity",
    )
    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "typed-assignment-round-trip"},
    )
    relation_result = append_knowledge(
        relation,
        "store-v3-typed-target-relation",
        "relation",
    )

    typed_targets = (
        (
            "entity",
            "entity.kind",
            "entity.kind.person",
            entity_a["body"]["entity"]["entity_id"],
            entity_a_result,
            "store-v3-typed-entity-assignment",
            "2026-12-09T12:10:00Z",
        ),
        (
            "relation",
            "relation.kind",
            "relation.kind.supports",
            relation["body"]["relation"]["relation_id"],
            relation_result,
            "store-v3-typed-relation-assignment",
            "2026-12-09T12:11:00Z",
        ),
    )
    assignment_results = []
    for target_type, facet_id, value, target_id, knowledge_result, event_id, created_at in typed_targets:
        assignment = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            value=value,
            created_at=created_at,
        )
        assignment["facet_id"] = facet_id
        assignment["target"] = {
            "target_type": target_type,
            "target_id": target_id,
            "content_hash": knowledge_result.object_sha256,
            "source_commit_sha": knowledge_result.commit_sha,
        }
        assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
        assignment_results.append(
            store.append_record_v3(**_v3_assignment_args(assignment, event_id))
        )

    final_commit = assignment_results[-1].commit_sha
    page = MemoryReader(port).read_catalogue_page(
        "facet_assignments",
        limit=10,
        commit_sha=final_commit,
    )
    assert len(page["items"]) == 2
    assert set(page["items"]) == {
        item.object_sha256 for item in assignment_results
    }

    audited = audit_event_ledger_stream(
        port,
        final_commit,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 5
    assert audited.facet_assignment_events_verified == 2
    assert audited.orphan_facet_assignment_reference_count == 0
    assert dict(audited.catalogue_object_family_counts or ()) == {
        "knowledge_records": 3,
        "interaction_records": 0,
        "facet_assignments": 2,
        "computation_artifacts": 0,
    }


def test_v3_typed_assignment_content_hash_must_resolve_exact_registry_revision() -> None:
    store = MemoryStore(_candidate_port())
    entity_a_v1 = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/typed-content-hash-a",
        "Synthetic Typed Hash A",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/typed-content-hash-b",
        "Synthetic Typed Hash B",
    )
    entity_a_v2 = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/person/typed-content-hash-a",
        "Synthetic Typed Hash A revised",
        supersedes=entity_a_v1["record_id"],
    )
    entity_a_v2["created_at"] = "2026-12-09T12:01:00Z"
    entity_a_v2["record_id"] = logical_record_id(entity_a_v2, "record_id")
    relation = _candidate_relation_record(
        "supports",
        entity_a_v1["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "exact-typed-target-digest"},
    )
    relation["created_at"] = "2026-12-09T12:02:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")

    records = [entity_a_v1, entity_b, entity_a_v2, relation]
    raw_by_digest = {
        content_digest(raw): raw
        for raw in (canonical_json_bytes(record) for record in records)
    }
    ordered_entries = [
        (sequence, digest)
        for sequence, digest in enumerate(raw_by_digest)
    ]
    paths_by_digest = {
        f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json": raw
        for digest, raw in raw_by_digest.items()
    }

    class OrderedIndex:
        def __init__(self) -> None:
            self.nodes = {}
            self.refs = {}

        def page(self, start: int, count: int):
            return ordered_entries[start:start + count]

    class MembershipIndex:
        def __init__(self) -> None:
            self.nodes = {}
            self.refs = {}

        def get(self, digest: str):
            return digest if digest in raw_by_digest else None

    def validate_target(target_type: str, target_id: str, content_hash) -> None:
        index_pair = SimpleNamespace(
            ordered=OrderedIndex(),
            membership=MembershipIndex(),
        )
        store._validate_candidate_entity_registry_append(
            "a" * 40,
            index_pair,
            len(ordered_entries),
            None,
            lambda _head, path: paths_by_digest.get(path),
            expected_target={
                "target_type": target_type,
                "target_id": target_id,
                "content_hash": content_hash,
            },
        )

    entity_id = entity_a_v1["body"]["entity"]["entity_id"]
    relation_id = relation["body"]["relation"]["relation_id"]
    entity_a_v1_sha = content_digest(canonical_json_bytes(entity_a_v1))
    entity_a_v2_sha = content_digest(canonical_json_bytes(entity_a_v2))
    relation_sha = content_digest(canonical_json_bytes(relation))

    # New V3 writes bind to one exact immutable revision, including a
    # historical revision. Hashless legacy references remain a Reader-only
    # compatibility path and cannot be created by the V3 writer.
    validate_target("entity", entity_id, entity_a_v1_sha)
    validate_target("entity", entity_id, entity_a_v2_sha)
    validate_target("relation", relation_id, relation_sha)

    with pytest.raises(
        MemorySchemaError,
        match="content hash must identify an exact immutable revision",
    ):
        validate_target("entity", entity_id, None)

    with pytest.raises(
        MemorySchemaError,
        match="content hash does not resolve to the exact target revision",
    ):
        validate_target("entity", entity_id, "sha256:" + "f" * 64)

    with pytest.raises(
        MemorySchemaError,
        match="content hash does not resolve to the exact target revision",
    ):
        validate_target("entity", entity_id, relation_sha)

    with pytest.raises(
        MemorySchemaError,
        match="content hash must identify an exact immutable revision",
    ):
        validate_target("entity", entity_id, "not-a-sha256")


# Exact-snapshot, retry and fail-closed lineage regressions.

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


def test_v3_cardinality_one_releases_rejected_proposal_for_new_value() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    proposal = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
    )
    first = store.append_record_v3(
        **_v3_assignment_args(proposal, "store-v3-cardinality-rejected-proposal")
    )

    review_time = "2026-12-09T10:15:00Z"
    rejected = dict(proposal)
    rejected.update({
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
    rejected["assignment_id"] = logical_record_id(rejected, "assignment_id")
    reviewed = store.append_record_v3(
        **_v3_assignment_args(
            rejected,
            "store-v3-cardinality-rejected-successor",
            actor_type="user",
            actor_id="owner",
        )
    )
    assert reviewed.sequence == 2

    replacement = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.two",
        created_at="2026-12-09T10:20:00Z",
    )
    appended = store.append_record_v3(
        **_v3_assignment_args(
            replacement,
            "store-v3-cardinality-after-rejected-proposal",
        )
    )

    assert appended.sequence == 3
    assert appended.commit_sha == port.head
    assert port.commits == 3

    replay = store.append_record_v3(
        **_v3_assignment_args(
            replacement,
            "store-v3-cardinality-after-rejected-proposal",
        )
    )
    assert replay.idempotent_replay is True
    assert replay.commit_sha == appended.commit_sha
    assert port.commits == 3

    active_conflict = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-09T10:25:00Z",
    )
    with pytest.raises(MemorySchemaError, match="candidate facet assignment failed"):
        store.append_record_v3(
            **_v3_assignment_args(
                active_conflict,
                "store-v3-cardinality-after-replacement-conflict",
            )
        )
    assert port.head == appended.commit_sha
    assert port.commits == 3

    audited = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.facet_assignment_events_verified == 3


def test_v3_cardinality_one_allows_non_overlapping_windows_and_still_rejects_overlap() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    first = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-09T10:00:00Z",
    )
    first["valid_from"] = "2026-12-01T00:00:00Z"
    first["valid_until"] = "2026-12-10T00:00:00Z"
    first["assignment_id"] = logical_record_id(first, "assignment_id")
    first_result = store.append_record_v3(
        **_v3_assignment_args(first, "store-v3-cardinality-window-first")
    )

    adjacent = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.two",
        created_at="2026-12-09T10:05:00Z",
    )
    adjacent["valid_from"] = "2026-12-10T00:00:00Z"
    adjacent["valid_until"] = "2026-12-20T00:00:00Z"
    adjacent["assignment_id"] = logical_record_id(adjacent, "assignment_id")
    adjacent_result = store.append_record_v3(
        **_v3_assignment_args(
            adjacent,
            "store-v3-cardinality-window-adjacent",
        )
    )

    assert first_result.sequence == 1
    assert adjacent_result.sequence == 2

    audited = audit_event_ledger_stream(
        port,
        adjacent_result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.facet_assignment_events_verified == 2

    overlapping = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-09T10:10:00Z",
    )
    overlapping["valid_from"] = "2026-12-09T23:59:59Z"
    overlapping["valid_until"] = "2026-12-15T00:00:00Z"
    overlapping["assignment_id"] = logical_record_id(overlapping, "assignment_id")
    before_head = port.head
    before_commits = port.commits

    with pytest.raises(MemorySchemaError, match="candidate facet assignment failed"):
        store.append_record_v3(
            **_v3_assignment_args(
                overlapping,
                "store-v3-cardinality-window-overlap",
            )
        )

    assert port.head == before_head
    assert port.commits == before_commits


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

    def competing_commit_files(updates, *, expected_head, message, branch=BRANCH, **commit_options):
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
            **commit_options,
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
        "source_commit_sha": target_result.commit_sha,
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



# Legacy EventRecord marker detection and malformed-history fail-closed checks.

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

def test_v3_writer_rejects_non_builtin_record_kind_before_port_reads() -> None:
    class HostileRecordKind(str):
        def __hash__(self):
            raise AssertionError("caller-controlled record_kind __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled record_kind __eq__ must not run")

    for index, invalid_kind in enumerate(([], HostileRecordKind("interaction_record"))):
        port = _candidate_port()

        def unexpected_branch_head(*_args, **_kwargs):
            raise AssertionError("invalid record_kind must be rejected before adapter IO")

        port.branch_head = unexpected_branch_head
        with pytest.raises(
            ValueError,
            match="candidate v3 Store supports knowledge_record",
        ):
            MemoryStore(port).append_record_v3(
                sample_interaction(content="invalid candidate V3 record-kind selector"),
                record_kind=invalid_kind,
                event_id=f"store-v3-invalid-record-kind-{index}",
                actor_type="user",
                actor_id="synthetic-test",
                created_at="2026-12-09T12:00:00Z",
                target_type="interaction",
            )

def test_v3_store_rejects_entity_knowledge_target_type_mismatch_before_commit() -> None:
    port = _candidate_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)
    entity = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/v3/person/wrong-target-type",
        "Synthetic Target",
    )
    before_head = port.head
    before_commits = port.commits

    with pytest.raises(
        ValueError,
        match="entity/relation knowledge events require a matching target_type",
    ):
        store.append_record_v3(
            entity,
            record_kind="knowledge_record",
            event_id="v3-knowledge-wrong-target-type",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=entity["created_at"],
            target_type="relation",
        )

    assert port.head == before_head
    assert port.commits == before_commits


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


def test_v3_writer_rejects_hostile_event_metadata_strings_before_adapter_io() -> None:
    class HostileMetadataString(str):
        def __hash__(self):
            raise AssertionError("caller-controlled metadata __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled metadata __eq__ must not run")

        def __bool__(self):
            raise AssertionError("caller-controlled metadata __bool__ must not run")

        def replace(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled timestamp replace must not run")

        def encode(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled event ID encode must not run")

    invalid_fields = ("event_id", "actor_type", "actor_id", "target_type", "created_at")
    for index, field in enumerate(invalid_fields):
        port = _candidate_port()

        def unexpected_branch_head(*_args, **_kwargs):
            raise AssertionError("hostile event metadata must be rejected before adapter IO")

        port.branch_head = unexpected_branch_head
        kwargs = {
            "record": sample_interaction(content="invalid candidate V3 event metadata"),
            "record_kind": "interaction_record",
            "event_id": f"store-v3-hostile-event-metadata-{index}",
            "actor_type": "user",
            "actor_id": "synthetic-test",
            "created_at": "2026-12-09T12:00:00Z",
            "target_type": "interaction",
        }
        kwargs[field] = HostileMetadataString("invalid")
        with pytest.raises(ValueError):
            MemoryStore(port).append_record_v3(**kwargs)


def test_event_auditor_binds_typed_facet_targets_to_prior_exact_registry_revisions() -> None:
    from sfra_memory.entity_registry_stream import (
        EntityRegistryStreamAudit,
        EntityRegistryStreamAuditError,
    )
    from sfra_memory.event_ledger import _validate_facet_assignment_registry_target

    entity_a_v1 = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/auditor-revision-a",
        "Synthetic Auditor Entity A v1",
    )
    entity_a_v2 = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/auditor-revision-a",
        "Synthetic Auditor Entity A v2",
        supersedes=entity_a_v1["record_id"],
    )
    entity_a_v2["created_at"] = "2026-12-09T12:01:00Z"
    entity_a_v2["record_id"] = logical_record_id(entity_a_v2, "record_id")
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/auditor-revision-b",
        "Synthetic Auditor Entity B",
    )
    relation = _candidate_relation_record(
        "supports",
        entity_a_v1["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "auditor-exact-revision"},
    )
    relation["created_at"] = "2026-12-09T12:02:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")

    digest_a_v1 = content_digest(canonical_json_bytes(entity_a_v1))
    digest_a_v2 = content_digest(canonical_json_bytes(entity_a_v2))
    digest_b = content_digest(canonical_json_bytes(entity_b))
    digest_relation = content_digest(canonical_json_bytes(relation))

    audit = EntityRegistryStreamAudit()
    target_a = {
        "target_type": "entity",
        "target_id": entity_a_v1["body"]["entity"]["entity_id"],
        "content_hash": digest_a_v1,
    }
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="entity target is missing from prior Entity Registry events",
    ):
        _validate_facet_assignment_registry_target(target_a, audit)

    audit.add_knowledge_record(entity_a_v1, object_sha256=digest_a_v1)
    _validate_facet_assignment_registry_target(target_a, audit)
    # Legacy hashless references remain valid when their stable ID is prior.
    _validate_facet_assignment_registry_target(
        {
            "target_type": "entity",
            "target_id": entity_a_v1["body"]["entity"]["entity_id"],
        },
        audit,
    )

    # A stable ID alone cannot make a future revision digest visible early.
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="content hash does not match a prior Entity Registry revision",
    ):
        _validate_facet_assignment_registry_target(
            {
                "target_type": "entity",
                "target_id": entity_a_v1["body"]["entity"]["entity_id"],
                "content_hash": digest_a_v2,
            },
            audit,
        )

    audit.add_knowledge_record(entity_b, object_sha256=digest_b)
    audit.add_knowledge_record(entity_a_v2, object_sha256=digest_a_v2)
    _validate_facet_assignment_registry_target(
        {
            "target_type": "entity",
            "target_id": entity_a_v1["body"]["entity"]["entity_id"],
            "content_hash": digest_a_v2,
        },
        audit,
    )
    audit.add_knowledge_record(relation, object_sha256=digest_relation)
    _validate_facet_assignment_registry_target(
        {
            "target_type": "relation",
            "target_id": relation["body"]["relation"]["relation_id"],
            "content_hash": digest_relation,
        },
        audit,
    )
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="content hash does not match a prior Entity Registry revision",
    ):
        _validate_facet_assignment_registry_target(
            {
                "target_type": "relation",
                "target_id": relation["body"]["relation"]["relation_id"],
                "content_hash": digest_b,
            },
            audit,
        )

    audit.validate()


def test_v3_writer_validates_relation_facet_assignment_targets_against_exact_registry() -> None:
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    _install_candidate_knowledge_schema(port)

    snapshot = port.snapshots[port.head]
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

    assignment_schema_path = "memory/v1/schemas/facet-assignment.schema.json"
    assignment_schema = json.loads(snapshot[assignment_schema_path])
    assignment_schema["properties"]["target"]["properties"]["target_type"] = {
        "enum": ["artifact", "relation"],
    }
    snapshot[assignment_schema_path] = canonical_json_bytes(assignment_schema)

    store = MemoryStore(port)
    entity_a = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/v3/relation-assignment/entity-a",
        "Synthetic relation assignment endpoint A",
    )
    entity_b = _candidate_entity_record(
        "sfra",
        "person",
        "fixture/v3/relation-assignment/entity-b",
        "Synthetic relation assignment endpoint B",
    )

    first = store.append_record_v3(
        entity_a,
        record_kind="knowledge_record",
        event_id="v3-relation-assignment-entity-a",
        actor_type="system",
        actor_id="synthetic-relation-assignment-test",
        created_at=entity_a["created_at"],
        target_type="entity",
    )
    second = store.append_record_v3(
        entity_b,
        record_kind="knowledge_record",
        event_id="v3-relation-assignment-entity-b",
        actor_type="system",
        actor_id="synthetic-relation-assignment-test",
        created_at=entity_b["created_at"],
        target_type="entity",
    )

    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "synthetic-relation-assignment"},
    )
    relation["created_at"] = "2026-12-09T12:01:00Z"
    relation["record_id"] = logical_record_id(relation, "record_id")
    relation_result = store.append_record_v3(
        relation,
        record_kind="knowledge_record",
        event_id="v3-relation-assignment-relation",
        actor_type="system",
        actor_id="synthetic-relation-assignment-test",
        created_at=relation["created_at"],
        target_type="relation",
    )

    assignment = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        created_at="2026-12-09T12:02:00Z",
    )
    relation_id = relation["body"]["relation"]["relation_id"]
    assignment["target"].update({
        "target_type": "relation",
        "target_id": relation_id,
        "content_hash": relation_result.object_sha256,
        "source_commit_sha": relation_result.commit_sha,
    })
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    assignment_args = _v3_assignment_args(
        assignment,
        "v3-relation-assignment-valid-target",
    )
    appended = store.append_record_v3(**assignment_args)
    assert (first.sequence, second.sequence, relation_result.sequence, appended.sequence) == (1, 2, 3, 4)

    final_snapshot = port.snapshots[appended.commit_sha]
    event = json.loads(final_snapshot[event_record_path(appended.event_sha256)])
    sidecar = json.loads(final_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    assert event["target"] == {
        "target_type": "facet_assignment",
        "target_id": assignment["assignment_id"],
    }
    assert sidecar["event_count"] == 4
    assert sidecar["assignment_event_count"] == 1

    missing_relation_assignment = dict(assignment)
    missing_relation_assignment["target"] = dict(assignment["target"])
    missing_relation_assignment["target"]["target_id"] = "rel:" + ("f" * 64)
    missing_relation_assignment["created_at"] = "2026-12-09T12:03:00Z"
    missing_relation_assignment["assignment_id"] = logical_record_id(
        missing_relation_assignment,
        "assignment_id",
    )
    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)

    with pytest.raises(
        MemorySchemaError,
        match="candidate facet assignment relation target is missing from the exact knowledge registry",
    ):
        store.append_record_v3(
            **_v3_assignment_args(
                missing_relation_assignment,
                "v3-relation-assignment-missing-target",
            )
        )

    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


@pytest.mark.parametrize(
    "event_count",
    [
        pytest.param(True, id="boolean-is-not-an-integer-count"),
        pytest.param(-1, id="negative-event-count"),
        pytest.param(100_001, id="over-bootstrap-limit"),
    ],
)
def test_v3_legacy_lineage_bootstrap_fails_before_scanning_unbounded_event_history(
    event_count: int,
) -> None:
    store = MemoryStore(_candidate_port())
    page_calls = []
    read_calls = []

    class EventPair:
        def page(self, *_args, **_kwargs):
            page_calls.append(True)
            raise AssertionError("an invalid event count must fail before page traversal")

    pair = EventPair()
    pair.event_count = event_count
    store._read_exact_candidate_file = lambda *_args: read_calls.append(_args)

    with pytest.raises(
        MemoryStoreError,
        match="legacy candidate EventLedger history exceeds the 100000-event lineage bootstrap limit",
    ):
        store._candidate_event_history_has_facet_assignments("a" * 40, pair)

    assert page_calls == []
    assert read_calls == []


def test_v2_assignment_validator_keeps_boolean_cardinality_contract() -> None:
    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    assignment = _v3_assignment_with_taxonomy(taxonomy_sha)
    store = MemoryStore(port)
    catalogue = json.loads(
        port.snapshots[port.head]["memory/v1/catalogue/current.json"]
    )
    lineage = FacetAssignmentLineageIndex.create_empty(commit_sha=port.head)

    arguments = {
        "head": port.head,
        "catalogue": catalogue,
        "lineage": lineage,
        "assignment": assignment,
        "actor_type": "assistant",
        "actor_id": "model",
        "event_created_at": assignment["created_at"],
        "next_sequence": 1,
    }

    # The existing candidate V2 EventLedger planner requires an exact bool.
    v2_result = store._validate_candidate_facet_assignment_append(**arguments)
    assert type(v2_result) is bool
    assert v2_result is True

    # V3 opts into the additional registry/cardinality-replacement result.
    v3_result = store._validate_candidate_facet_assignment_append(
        **arguments,
        candidate_v3=True,
    )
    assert v3_result == (True, False)


def test_v3_lineage_bootstrap_rejects_history_over_event_limit_before_page_or_file_reads() -> None:
    from sfra_memory.store import _MAX_CANDIDATE_FACET_LINEAGE_BOOTSTRAP_EVENTS

    class OverLimitEventPair:
        event_count = _MAX_CANDIDATE_FACET_LINEAGE_BOOTSTRAP_EVENTS + 1

        def page(self, *_args, **_kwargs):
            pytest.fail("over-limit bootstrap must reject before traversing an EventLedger page")

    port = _candidate_port()
    store = MemoryStore(port)

    def unexpected_file_read(_head, _path):
        pytest.fail("over-limit bootstrap must reject before reading an EventRecord")

    store._read_exact_candidate_file = unexpected_file_read
    with pytest.raises(MemoryStoreError, match="lineage bootstrap limit"):
        store._candidate_event_history_has_facet_assignments(
            port.head,
            OverLimitEventPair(),
        )


def test_v3_legacy_lineage_bootstrap_detects_assignment_event_type_prefix() -> None:
    raw = canonical_json_bytes({
        "format": "sfra.memory.event.v1",
        "schema_version": 1,
        "event_id": "legacy-facet-marker",
        "sequence": 1,
        "event_type": "facet_assignment_legacy_variant",
        "created_at": "2026-12-09T12:00:00Z",
        "actor": {"actor_type": "system", "actor_id": "legacy-bootstrap-test"},
        "target": {"target_type": "artifact", "target_id": "artifact-1"},
        "payload_sha256": content_digest(b"{}"),
        "previous_event_sha256": None,
        # Older envelopes may carry neither assignment marker here nor on target.
        "metadata": {"record_kind": "interaction_record"},
    })
    digest = content_digest(raw)

    class CachedTree:
        def __init__(self) -> None:
            self.nodes = {}
            self.refs = {}

    class LegacyEventPair:
        event_count = 1

        def __init__(self) -> None:
            self.ordered = CachedTree()
            self.event_ids = CachedTree()
            self.event_digests = CachedTree()
            self.payload_chunks = CachedTree()

        def page(self, start: int, _limit: int):
            assert start == 0
            return [(1, digest)]

        def verify_event(self, event_id: str, event_sha256: str, sequence: int) -> None:
            assert event_id == "legacy-facet-marker"
            assert event_sha256 == digest
            assert sequence == 1

    store = MemoryStore(_candidate_port())
    store._read_exact_candidate_file = lambda _head, _path: raw

    assert store._candidate_event_history_has_facet_assignments(
        "a" * 40,
        LegacyEventPair(),
    ) is True


def test_v3_auditor_rejects_overlapping_cardinality_values_even_with_future_representative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.store as store_module
    from sfra_memory.event_ledger import EventLedgerStreamAuditError, audit_event_ledger_stream

    port = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(port)
    store = MemoryStore(port)

    first = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.one",
        created_at="2026-12-09T10:00:00Z",
    )
    first["valid_from"] = "2026-12-01T00:00:00Z"
    first["valid_until"] = "2026-12-10T00:00:00Z"
    first["assignment_id"] = logical_record_id(first, "assignment_id")
    store.append_record_v3(
        **_v3_assignment_args(first, "store-v3-audit-overlap-first")
    )

    # Deliberately bypass only the Store's cardinality decision to simulate a
    # corrupt/legacy writer. Taxonomy, record schema, event and lineage checks
    # remain enabled; the exact-commit Auditor must detect the conflict.
    monkeypatch.setattr(
        store_module,
        "validate_cardinality_one_assignment",
        lambda *args, **kwargs: True,
    )
    conflicting = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        value="artifact.kind.two",
        created_at="2026-12-09T10:05:00Z",
    )
    conflicting["valid_from"] = "2026-12-09T23:59:59Z"
    conflicting["valid_until"] = "2026-12-15T00:00:00Z"
    conflicting["assignment_id"] = logical_record_id(conflicting, "assignment_id")
    appended = store.append_record_v3(
        **_v3_assignment_args(
            conflicting,
            "store-v3-audit-overlap-conflicting",
        )
    )

    with pytest.raises(EventLedgerStreamAuditError, match="single-cardinality facet"):
        audit_event_ledger_stream(
            port,
            appended.commit_sha,
            page_size=1,
            scan_orphan_event_records=True,
            scan_orphan_facet_assignment_references=True,
            scan_catalogue_objects=True,
        )



@pytest.mark.parametrize(
    "corruption",
    [
        "malformed-envelope",
        "wrong-ordered-sequence",
        "broken-previous-link",
        "event-id-root-mismatch",
    ],
)
def test_v3_lineage_bootstrap_validates_later_pages_after_early_assignment_marker(
    corruption: str,
) -> None:
    from sfra_memory.event_ledger import build_event_ledger_indexes

    store = MemoryStore(_candidate_port())
    indexed_events = []
    event_files = {}
    previous_event_sha256 = None

    for sequence in range(1, 130):
        event_id = f"legacy-page-event-{sequence:03d}"
        event = {
            "actor": {"actor_id": "legacy-user", "actor_type": "user"},
            "created_at": "2026-12-12T12:00:00Z",
            "event_id": event_id,
            "event_type": (
                "facet_assignment_proposed"
                if sequence == 1
                else "interaction_record_added"
            ),
            "format": "sfra.memory.event.v1",
            "metadata": (
                {"record_kind": "facet_assignment"}
                if sequence == 1
                else {"record_kind": "interaction_record"}
            ),
            "payload_sha256": "sha256:" + ("a" * 64),
            "previous_event_sha256": previous_event_sha256,
            "schema_version": 1,
            "sequence": sequence,
            "target": (
                {"target_id": "legacy-assignment", "target_type": "facet_assignment"}
                if sequence == 1
                else {
                    "target_id": f"legacy-interaction-{sequence}",
                    "target_type": "interaction",
                }
            ),
        }
        if sequence == 129:
            if corruption == "malformed-envelope":
                event["metadata"] = None
            elif corruption == "wrong-ordered-sequence":
                event["sequence"] = 130
            elif corruption == "broken-previous-link":
                event["previous_event_sha256"] = "sha256:" + ("f" * 64)

        raw = canonical_json_bytes(event)
        digest = content_digest(raw)
        event_files[event_record_path(digest)] = raw
        indexed_event_id = event_id
        if sequence == 129 and corruption == "event-id-root-mismatch":
            indexed_event_id = "legacy-page-event-index-mismatch"
        indexed_events.append((indexed_event_id, digest))
        previous_event_sha256 = digest

    event_pair, _root = build_event_ledger_indexes(
        indexed_events,
        leaf_capacity=8,
        fanout=4,
    )
    store._read_exact_candidate_file = lambda _head, path: event_files.get(path)

    with pytest.raises(
        MemoryStoreError,
        match="candidate historical event record 129",
    ):
        store._candidate_event_history_has_facet_assignments(
            "b" * 40,
            event_pair,
        )


def test_v3_lineage_bootstrap_scans_all_pages_before_returning_assignment_history() -> None:
    from sfra_memory.event_ledger import build_event_ledger_indexes

    store = MemoryStore(_candidate_port())
    indexed_events = []
    event_files = {}
    read_paths = []
    previous_event_sha256 = None

    for sequence in range(1, 130):
        event_id = f"legacy-valid-page-event-{sequence:03d}"
        event = {
            "actor": {"actor_id": "legacy-user", "actor_type": "user"},
            "created_at": "2026-12-12T12:00:00Z",
            "event_id": event_id,
            "event_type": (
                "facet_assignment_proposed"
                if sequence == 1
                else "interaction_record_added"
            ),
            "format": "sfra.memory.event.v1",
            "metadata": (
                {"record_kind": "facet_assignment"}
                if sequence == 1
                else {"record_kind": "interaction_record"}
            ),
            "payload_sha256": "sha256:" + ("a" * 64),
            "previous_event_sha256": previous_event_sha256,
            "schema_version": 1,
            "sequence": sequence,
            "target": (
                {"target_id": "legacy-assignment", "target_type": "facet_assignment"}
                if sequence == 1
                else {
                    "target_id": f"legacy-interaction-{sequence}",
                    "target_type": "interaction",
                }
            ),
        }
        raw = canonical_json_bytes(event)
        digest = content_digest(raw)
        path = event_record_path(digest)
        event_files[path] = raw
        indexed_events.append((event_id, digest))
        previous_event_sha256 = digest

    event_pair, _root = build_event_ledger_indexes(
        indexed_events,
        leaf_capacity=8,
        fanout=4,
    )

    def read_event(_head, path):
        read_paths.append(path)
        return event_files.get(path)

    store._read_exact_candidate_file = read_event

    assert store._candidate_event_history_has_facet_assignments(
        "c" * 40,
        event_pair,
    ) is True
    assert len(read_paths) == 129
    assert len(set(read_paths)) == 129




class _BudgetedCandidatePort:
    """In-memory candidate port that counts simulated GitHub GET attempts."""

    network_backed = True

    def __init__(self, delegate):
        # The wrapper deliberately advertises network-style read capabilities,
        # but all writes still land in the in-memory delegate. Make the
        # synthetic-only writer opt-in explicit on this exact adapter rather
        # than relying on __getattr__, which inspect.getattr_static bypasses.
        self.candidate_v3_write_enabled = True
        self.delegate = delegate
        self.request_budgets = []
        self.tree_budgets = []
        self.branch_head_budgets = []
        self.read_budgets = []
        self.assignment_object_paths = set()
        self.assignment_object_reads = 0
        self.api_get_attempts = 0
        self.tree_get_attempts = 0
        self.blob_get_attempts = 0
        self.branch_head_capability_lookups = 0
        self.budgeted_reader_lookups = 0

    def __getattr__(self, name):
        return getattr(self.delegate, name)

    @property
    def branch_head_with_budget(self):
        self.branch_head_capability_lookups += 1
        if self.branch_head_capability_lookups > 1:
            raise AssertionError("candidate V3 append must not reacquire its branch-head capability")
        return self._branch_head_with_budget

    def _record_branch_head(self, branch, *, request_budget=None):
        assert request_budget is not None
        self.branch_head_budgets.append(request_budget)
        if not any(request_budget is item for item in self.request_budgets):
            self.request_budgets.append(request_budget)
        request_budget.consume()
        self.api_get_attempts += 1
        return self.delegate.branch_head(branch)

    def _branch_head_with_budget(self, branch, *, request_budget=None):
        return self._record_branch_head(branch, request_budget=request_budget)

    def branch_head(self, branch, *, request_budget=None):
        return self._record_branch_head(branch, request_budget=request_budget)

    @property
    def read_file_streaming_with_budget(self):
        self.budgeted_reader_lookups += 1
        if self.budgeted_reader_lookups > 1:
            raise AssertionError("candidate V3 append must not reacquire its exact-read capability")
        return self._read_file_streaming_with_budget

    def _read_file_streaming_with_budget(
        self,
        commit_sha,
        path,
        *,
        tree_get_budget=None,
        request_budget=None,
    ):
        assert request_budget is not None
        self.read_budgets.append(request_budget)
        if not any(request_budget is item for item in self.request_budgets):
            self.request_budgets.append(request_budget)
        if tree_get_budget is not None:
            self.tree_budgets.append(tree_get_budget)
            tree_get_budget.consume()
            self.tree_get_attempts += 1
            self.api_get_attempts += 1
        request_budget.consume()
        self.blob_get_attempts += 1
        self.api_get_attempts += 1
        if path in self.assignment_object_paths:
            self.assignment_object_reads += 1
        return self.delegate.read_file(commit_sha, path)

    def reset_capability_lookups(self):
        self.branch_head_capability_lookups = 0
        self.budgeted_reader_lookups = 0


def test_v3_append_shares_one_real_get_budget_across_branch_schema_indexes_and_assignment_objects() -> None:
    delegate = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(delegate)
    port = _BudgetedCandidatePort(delegate)
    store = MemoryStore(port)

    assignment = _v3_assignment_with_taxonomy(taxonomy_sha)
    result = store.append_record_v3(
        **_v3_assignment_args(assignment, "v3-one-shared-get-budget")
    )

    assert result.sequence == 1
    assert len(port.request_budgets) == 1
    budget = port.request_budgets[0]
    assert port.branch_head_budgets == [budget]
    assert port.network_backed is True
    assert port.branch_head_capability_lookups == 1
    assert port.budgeted_reader_lookups == 1
    assert port.read_budgets
    assert all(item is budget for item in port.read_budgets)
    assert port.tree_budgets
    assert len({id(item) for item in port.tree_budgets}) == 1
    assert port.tree_budgets[0].parent is budget
    assert port.tree_get_attempts > 0
    assert port.api_get_attempts == port.tree_get_attempts + port.blob_get_attempts + 1
    assert port.api_get_attempts <= 256

    # Reopen the just-written lineage sidecar in a second invocation using a
    # valid reviewed successor. Each append must capture a fresh capability
    # snapshot and a fresh linked API/Tree budget pair exactly once.
    port.assignment_object_paths.add(result.object_path)
    port.reset_capability_lookups()
    port.request_budgets.clear()
    port.branch_head_budgets.clear()
    port.read_budgets.clear()
    port.tree_budgets.clear()
    port.assignment_object_reads = 0
    port.api_get_attempts = 0
    port.tree_get_attempts = 0
    port.blob_get_attempts = 0

    review_time = "2026-12-22T12:15:00Z"
    successor_assignment = dict(assignment)
    # The fixture deliberately keeps sfra.core in draft; the valid reviewed
    # successor for this lineage/budget test is therefore a rejection.
    successor_assignment.update({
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
    successor_assignment["assignment_id"] = logical_record_id(
        successor_assignment,
        "assignment_id",
    )
    successor = store.append_record_v3(
        **_v3_assignment_args(
            successor_assignment,
            "v3-one-shared-get-budget-lineage-reopen",
            actor_type="user",
            actor_id="owner",
        )
    )

    assert successor.sequence == 2
    assert successor.commit_sha != result.commit_sha
    assert len(port.request_budgets) == 1
    reopened_budget = port.request_budgets[0]
    assert port.branch_head_budgets == [reopened_budget]
    assert port.network_backed is True
    assert port.branch_head_capability_lookups == 1
    assert port.budgeted_reader_lookups == 1
    assert port.read_budgets
    assert all(item is reopened_budget for item in port.read_budgets)
    assert port.tree_budgets
    assert len({id(item) for item in port.tree_budgets}) == 1
    assert port.tree_budgets[0].parent is reopened_budget
    assert port.assignment_object_reads > 0
    assert port.tree_get_attempts > 0
    assert port.api_get_attempts == port.tree_get_attempts + port.blob_get_attempts + 1
    assert port.api_get_attempts <= 256


def test_v3_existing_lineage_reuses_one_shot_network_and_branch_capabilities() -> None:
    delegate = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(delegate)

    # Seed a valid V3 proposal and sidecar on a local adapter. The budgeted
    # adapter below must reopen this existing lineage without re-reading any
    # of its one-shot capability properties.
    proposal = _v3_assignment_with_taxonomy(taxonomy_sha)
    seeded = MemoryStore(delegate).append_record_v3(
        **_v3_assignment_args(proposal, "v3-one-shot-lineage-seed")
    )
    assert seeded.sequence == 1

    port = _BudgetedCandidatePort(delegate)
    port.assignment_object_paths.add(seeded.object_path)
    store = MemoryStore(port)
    review_time = "2026-12-22T12:15:00Z"
    reviewed = _v3_assignment_with_taxonomy(
        taxonomy_sha,
        state="rejected",
        origin="reviewer",
        created_at=review_time,
        supersedes=proposal["assignment_id"],
        review={
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "rejected",
        },
    )
    result = store.append_record_v3(
        **_v3_assignment_args(
            reviewed,
            "v3-one-shot-lineage-reopen",
            actor_type="user",
            actor_id="owner",
        )
    )

    assert result.sequence == 2
    assert port.network_backed is True
    assert port.branch_head_capability_lookups == 1
    assert port.budgeted_reader_lookups == 1
    assert len(port.request_budgets) == 1
    budget = port.request_budgets[0]
    assert port.branch_head_budgets == [budget]
    assert port.read_budgets
    assert all(item is budget for item in port.read_budgets)
    assert port.tree_budgets
    assert all(item.parent is budget for item in port.tree_budgets)


def test_v3_assignment_validation_stops_at_shared_get_budget_without_committing(monkeypatch) -> None:
    import sfra_memory.store as store_module

    delegate = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(delegate)
    port = _BudgetedCandidatePort(delegate)
    store = MemoryStore(port)

    # Distinct targets produce distinct cardinality-one groups. Each later
    # append must inspect the earlier assignment objects when validating the
    # complete current candidate lineage.
    for index in range(24):
        assignment = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            created_at=f"2026-12-22T12:{index:02d}:00Z",
        )
        assignment["target"]["target_id"] = f"artifact:budget-fixture-{index}"
        assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
        result = store.append_record_v3(
            **_v3_assignment_args(
                assignment,
                f"v3-budget-history-{index}",
            )
        )
        port.assignment_object_paths.add(result.object_path)
        port.reset_capability_lookups()

    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)
    port.assignment_object_reads = 0
    port.request_budgets.clear()
    port.branch_head_budgets.clear()
    port.read_budgets.clear()
    port.tree_budgets.clear()
    port.api_get_attempts = 0
    port.tree_get_attempts = 0
    port.blob_get_attempts = 0

    # Low per-call ceiling makes the regression deterministic while preserving
    # the production default (256) for normal candidate V3 writes.
    monkeypatch.setattr(
        store_module,
        "_MAX_CANDIDATE_V3_APPEND_GITHUB_GET_ATTEMPTS",
        64,
    )
    with pytest.raises(MemoryStoreError, match="GET budget"):
        next_assignment = _v3_assignment_with_taxonomy(
            taxonomy_sha,
            created_at="2026-12-22T13:00:00Z",
        )
        next_assignment["target"]["target_id"] = "artifact:budget-fixture-final"
        next_assignment["assignment_id"] = logical_record_id(
            next_assignment,
            "assignment_id",
        )
        store.append_record_v3(
            **_v3_assignment_args(
                next_assignment,
                "v3-budget-must-stop-before-commit",
            )
        )

    assert len(port.request_budgets) == 1
    assert port.network_backed is True
    assert port.branch_head_capability_lookups == 1
    assert port.budgeted_reader_lookups == 1
    assert port.api_get_attempts == 64
    assert port.assignment_object_reads > 0
    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots



def test_v3_store_appends_generic_knowledge_note_and_reader_restores_exact_commit() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.reader import MemoryReader

    port = _candidate_port()
    seed_candidate_assignment_environment(port)
    _install_candidate_knowledge_schema(port)

    schema_path = "memory/v1/schemas/knowledge-record.schema.json"
    knowledge_schema = json.loads(port.snapshots[port.head][schema_path])
    knowledge_schema["properties"]["record_kind"] = {
        "enum": ["note", "entity", "relation"],
    }
    port.snapshots[port.head][schema_path] = canonical_json_bytes(knowledge_schema)

    store = MemoryStore(port)
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "note",
        "created_at": "2026-12-22T13:15:00Z",
        "source": None,
        "body": {
            "label": "Synthetic V3 knowledge note",
            "content": "Candidate-only knowledge record for V3 writer coverage.",
        },
        "facet_assignments": [],
        "provenance": [{"origin": "synthetic_fixture"}],
    }
    append_args = {
        "record": record,
        "record_kind": "knowledge_record",
        "event_id": "store-v3-knowledge-note-1",
        "actor_type": "user",
        "actor_id": "synthetic-owner",
        "created_at": record["created_at"],
        "target_type": "document",
    }

    appended = store.append_record_v3(**append_args)

    assert appended.sequence == 1
    assert appended.idempotent_replay is False
    assert port.commits == 1
    snapshot = port.snapshots[appended.commit_sha]
    stored_record = json.loads(snapshot[appended.object_path])
    assert stored_record["record_kind"] == "note"
    assert stored_record["record_id"] == appended.logical_id

    event = json.loads(snapshot[event_record_path(appended.event_sha256)])
    assert event["event_type"] == "knowledge_record_added"
    assert event["target"] == {
        "target_type": "document",
        "target_id": appended.logical_id,
    }
    assert event["metadata"] == {"record_kind": "knowledge_record"}

    replay = store.append_record_v3(**append_args)
    assert replay.idempotent_replay is True
    assert replay.commit_sha == appended.commit_sha
    assert port.commits == 1

    queried = MemoryReader(port).query_knowledge_records(
        commit_sha=appended.commit_sha,
    )
    assert queried["memory_commit_sha"] == appended.commit_sha
    assert queried["total_matches"] == 1
    assert queried["results"][0]["record"] == stored_record
    assert queried["results"][0]["facet_assignments"] == []

    audited = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
    )
    assert audited.commit_sha == appended.commit_sha
    assert audited.event_count == 1
    assert audited.complete is True


@pytest.mark.parametrize(
    ("container_kind", "deepest"),
    [
        ("mapping", {"first": "a", "second": "b"}),
        ("list", ["a", "b"]),
        ("tuple", ("a", "b")),
    ],
)
def test_v3_direct_append_rejects_max_depth_container_before_graph_capture(
    monkeypatch: pytest.MonkeyPatch,
    container_kind: str,
    deepest: object,
) -> None:
    import sfra_memory.store as store_module

    # The V3 public writer enters the same bounded JSON graph preflight as V1/V2.
    # At depth 4 the deepest container is invalid. The 18-item budget is large
    # enough to reach it, but too small to enumerate its two children. Therefore
    # the expected nesting error proves depth is checked before child capture.
    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_DEPTH", 4)
    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_ITEMS", 18)

    record = sample_interaction(content="")
    nested: object = {"wrapped": deepest}
    record["entries"][0]["content"] = nested

    port = _candidate_port()
    original_head = port.head
    original_snapshots = len(port.snapshots)

    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the configured JSON nesting limit",
    ):
        MemoryStore(port).append_record_v3(
            record,
            record_kind="interaction_record",
            event_id=f"store-v3-depth-before-capture-{container_kind}",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == original_snapshots

def test_v3_writer_rejects_duplicate_keys_in_candidate_catalogue_before_write() -> None:
    port = _candidate_port()
    store = MemoryStore(port)
    record, chunks = _chunked_interaction()
    first = store.append_record_v3(
        **_append_args("store-v3-canonical-catalogue-first", record, chunks)
    )
    assert first.sequence == 1

    snapshot = port.snapshots[first.commit_sha]
    catalogue_path = "memory/v1/catalogue/current.json"
    raw = snapshot[catalogue_path]
    assert b'"generation":1' in raw
    snapshot[catalogue_path] = raw.replace(
        b'"generation":1',
        b'"generation":2,"generation":1',
        1,
    )

    before_head = port.head
    before_snapshot_count = len(port.snapshots)
    before_commit_count = port.commits
    next_record, next_chunks = _chunked_interaction()
    with pytest.raises(
        MemoryStoreError,
        match="candidate v2 catalogue is not canonical JSON",
    ):
        store.append_record_v3(
            **_append_args(
                "store-v3-canonical-catalogue-second",
                next_record,
                next_chunks,
            )
        )

    assert port.head == before_head
    assert len(port.snapshots) == before_snapshot_count
    assert port.commits == before_commit_count

def test_v3_writer_rejects_duplicate_keys_in_existing_event_ledger_head_before_write() -> None:
    port = _candidate_port()
    store = MemoryStore(port)
    record, chunks = _chunked_interaction()
    first = store.append_record_v3(
        **_append_args("store-v3-canonical-head-first", record, chunks)
    )
    assert first.sequence == 1

    snapshot = port.snapshots[first.commit_sha]
    raw = snapshot[EVENT_LEDGER_HEAD_PATH]
    assert b'"sequence":1' in raw
    # The parser would retain sequence=1 and accept the logical fields, but
    # these bytes are ambiguous and cannot be a canonical V2/V3 EventLedger HEAD.
    snapshot[EVENT_LEDGER_HEAD_PATH] = raw.replace(
        b'"sequence":1',
        b'"sequence":2,"sequence":1',
        1,
    )

    before_head = port.head
    before_snapshot_count = len(port.snapshots)
    before_commit_count = port.commits
    next_record, next_chunks = _chunked_interaction()

    with pytest.raises(
        MemoryStoreError,
        match="candidate EventLedger HEAD is not canonical JSON",
    ):
        store.append_record_v3(
            **_append_args(
                "store-v3-canonical-head-second",
                next_record,
                next_chunks,
            )
        )

    assert port.head == before_head
    assert len(port.snapshots) == before_snapshot_count
    assert port.commits == before_commit_count

def test_v3_append_captures_budgeted_branch_head_capability_once() -> None:
    delegate = _candidate_port()
    taxonomy_sha = _seed_v3_assignment_environment(delegate)

    class OneShotBudgetedBranchHeadPort(_BudgetedCandidatePort):
        def __init__(self, wrapped):
            super().__init__(wrapped)
            self.branch_head_capability_lookups = 0
            self._captured_branch_head = self._branch_head_with_budget

        @property
        def branch_head_with_budget(self):
            self.branch_head_capability_lookups += 1
            if self.branch_head_capability_lookups > 1:
                raise AssertionError(
                    "Store must reuse the captured budgeted branch-head capability"
                )
            return self._captured_branch_head

        def _branch_head_with_budget(self, branch, *, request_budget=None):
            return super().branch_head(branch, request_budget=request_budget)

    port = OneShotBudgetedBranchHeadPort(delegate)
    store = MemoryStore(port)
    assignment = _v3_assignment_with_taxonomy(taxonomy_sha)

    result = store.append_record_v3(
        **_v3_assignment_args(assignment, "v3-one-shot-branch-head-capability")
    )

    assert result.sequence == 1
    assert port.branch_head_capability_lookups == 1
    assert len(port.request_budgets) == 1
    assert port.branch_head_budgets == port.request_budgets
    assert all(item is port.request_budgets[0] for item in port.read_budgets)
    assert port.tree_budgets
    assert all(item.parent is port.request_budgets[0] for item in port.tree_budgets)


def test_v3_event_ledger_parse_object_rejects_noncanonical_json() -> None:
    from sfra_memory.event_ledger_v3_store import _parse_object

    class MinimalStore:
        @staticmethod
        def _json_object(raw: bytes, label: str) -> dict[str, object]:
            return json.loads(raw.decode("utf-8"))

    with pytest.raises(MemoryStoreError, match="candidate V3 object is not canonical JSON"):
        _parse_object(
            MinimalStore(),
            b'{"value":1, "value":1}',
            "candidate V3 object",
        )

    assert _parse_object(
        MinimalStore(),
        b'{"value":1}',
        "candidate V3 object",
    ) == {"value": 1}


@pytest.mark.parametrize("legacy_mutation", ["nonempty", "duplicate_key"])
def test_v3_writer_rejects_legacy_history_after_v3_bootstrap_without_commit(
    legacy_mutation: str,
) -> None:
    port = _candidate_port()
    store = MemoryStore(port)
    record, chunks = _chunked_interaction()

    first = store.append_record_v3(
        **_append_args("store-v3-legacy-history-first", record, chunks)
    )
    assert first.sequence == 1
    snapshot = port.snapshots[first.commit_sha]
    legacy_path = v3_store_module._LEGACY_HEAD_PATH
    legacy_raw = snapshot[legacy_path]

    # The V1 HEAD is a separate legacy file and must remain pinned empty for
    # every V3 append, including after a valid V3 EventLedger HEAD exists.
    if legacy_mutation == "nonempty":
        legacy = json.loads(legacy_raw)
        legacy.update({
            "sequence": 1,
            "event_id": "preexisting-v1-event",
            "event_sha256": "sha256:" + ("a" * 64),
        })
        snapshot[legacy_path] = canonical_json_bytes(legacy)
    else:
        assert b'"sequence":0' in legacy_raw
        snapshot[legacy_path] = legacy_raw.replace(
            b'"sequence":0',
            b'"sequence":1,"sequence":0',
            1,
        )

    before_head = port.head
    before_snapshot_count = len(port.snapshots)
    before_commit_count = port.commits
    next_record, next_chunks = _chunked_interaction()

    with pytest.raises(
        MemoryStoreError,
        match="candidate v3 EventLedger append requires the exact pinned legacy V1 event head to remain empty",
    ):
        store.append_record_v3(
            **_append_args(
                "store-v3-legacy-history-second",
                next_record,
                next_chunks,
            )
        )

    assert port.head == before_head
    assert len(port.snapshots) == before_snapshot_count
    assert port.commits == before_commit_count

@pytest.mark.parametrize(
    ("network_backed", "is_network_backed"),
    [
        (False, 1),
        (False, "false"),
        (0, False),
    ],
)
def test_v3_append_rejects_malformed_network_markers_before_any_io(
    network_backed,
    is_network_backed,
) -> None:
    from sfra_memory.store import MemoryStore, MemoryStoreError

    wrapped = _candidate_port()
    calls = {"branch_head": 0, "file_read": 0, "commit": 0}

    class InvalidMarkerPort:
        # Keep the explicit synthetic fixture opt-in. Malformed network
        # markers must still force the fail-closed network classification.
        candidate_v3_write_enabled = True

        def __init__(self) -> None:
            self.network_backed = network_backed
            self.is_network_backed = is_network_backed

        def __getattr__(self, name):
            if name == "read_file_streaming_with_budget":
                # A malformed marker must never be treated as local merely
                # because the wrapper has no budgeted network reader.
                raise AttributeError(name)
            target = getattr(wrapped, name)
            if name in {"branch_head", "branch_head_with_budget"}:
                def counted(*args, **kwargs):
                    calls["branch_head"] += 1
                    return target(*args, **kwargs)
                return counted
            if name in {"read_file", "read_file_streaming"}:
                def counted(*args, **kwargs):
                    calls["file_read"] += 1
                    return target(*args, **kwargs)
                return counted
            if name in {"commit_files", "commit_files_with_budget"}:
                def counted(*args, **kwargs):
                    calls["commit"] += 1
                    return target(*args, **kwargs)
                return counted
            return target

    record, chunks = _chunked_interaction()
    port = InvalidMarkerPort()

    with pytest.raises(MemoryStoreError):
        MemoryStore(port).append_record_v3(
            **_append_args("store-v3-invalid-network-marker", record, chunks)
        )

    assert calls == {"branch_head": 0, "file_read": 0, "commit": 0}

def test_v3_catalogue_root_preflight_does_not_resolve_local_streaming_descriptor_for_network_ports(
    monkeypatch,
) -> None:
    root_bytes = b"{}"
    root_digest = content_digest(root_bytes)
    family = "knowledge_records"
    root_path = (
        f"memory/v1/catalogue/index-roots/{family}/sha256/"
        f"{root_digest.split(':', 1)[1]}.json"
    )
    catalogue = {
        "catalogue_indexes": {
            family: {
                "count": 0,
                "path": root_path,
                "sha256": root_digest,
            }
        }
    }
    getter_calls = {"count": 0}
    budgeted_reader = object()

    class NetworkPort:
        network_backed = True

        @property
        def read_file_streaming(self):
            getter_calls["count"] += 1
            raise AssertionError(
                "local streaming descriptor must not execute for a network-backed V3 root"
            )

    port = NetworkPort()
    fake_store = SimpleNamespace(
        port=port,
        _candidate_v3_read_budgets=lambda: (object(), object()),
        _candidate_v3_read_context=lambda: SimpleNamespace(
            network_backed=True,
            budgeted_reader=budgeted_reader,
            branch_head_with_budget=object(),
        ),
    )
    observed = {}

    def fake_from_root_descriptor(
        supplied_port,
        head,
        supplied_root_bytes,
        **kwargs,
    ):
        observed["port"] = supplied_port
        observed["head"] = head
        observed["root_bytes"] = supplied_root_bytes
        observed.update(kwargs)
        return SimpleNamespace(
            ordered=SimpleNamespace(root=SimpleNamespace(count=0)),
        )

    monkeypatch.setattr(
        v3_store_module,
        "_read_exact",
        lambda _store, _head, _path: root_bytes,
    )
    monkeypatch.setattr(
        v3_store_module.CatalogueIndexPair,
        "from_root_descriptor",
        staticmethod(fake_from_root_descriptor),
    )

    pair, pointer, resolved_path, resolved_root_bytes = v3_store_module._catalogue_index(
        fake_store,
        "a" * 40,
        catalogue,
        family,
    )

    assert getter_calls["count"] == 0
    assert observed["port"] is port
    assert observed["read_path_streaming"] is False
    assert observed["budgeted_reader"] is budgeted_reader
    assert pair.ordered.root.count == 0
    assert pointer == catalogue["catalogue_indexes"][family]
    assert resolved_path == root_path
    assert resolved_root_bytes == root_bytes

