import hashlib
import json

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EventLedgerIndexPair,
    event_id_key,
    event_ledger_node_path,
    event_ledger_root_path,
    event_payload_object_path,
    event_record_path,
)
from sfra_memory.event_ledger_payload_contract import (
    EVENT_LEDGER_V3_FORMAT,
    PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1,
)
from sfra_memory.event_ledger_payload_index import EventLedgerPayloadChunkIndex
from sfra_memory.payload_chunk_manifest import (
    PayloadChunkManifestPart,
    build_payload_chunk_manifest_v2,
)
from sfra_memory.payload_chunks import FLAT_SHA256_V1, SHA256_PREFIX_2_V1, payload_chunk_path
from sfra_memory.payload_chunk_location_objects import payload_chunk_location_object_path
from sfra_memory.store import MemoryStore, MemoryStoreError
from sfra_memory.github_gitdata import (
    MAX_BLOB_BYTES,
    MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
    MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
    PAYLOAD_LOCATION_DESCRIPTOR_DIRECTORY,
    BranchConflict,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
)
from sfra_memory.catalogue_index import CatalogueIndexError, CatalogueIndexPair
from sfra_memory.event_ledger_v3_writer_index import EventLedgerV3IndexWriter, EventLedgerV3WriterError
import sfra_memory.event_ledger_v3_store as v3_store_module
from sfra_memory.event_ledger_v3_store import _load_v3_writer
from sfra_memory.payload_chunk_location_objects import build_payload_chunk_location_object
from types import SimpleNamespace

from test_store import (
    BRANCH,
    HEAD_1,
    FakeGitDataPort,
    make_v2_fake_port,
    sample_interaction,
)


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

    candidate.budgeted_tree_entry_scans = []
    candidate.budgeted_namespace_scopes = []
    candidate.namespace_inventory_gets_per_namespace = 0
    candidate.budgeted_tree_gets = []
    candidate._budgeted_tree_directory_cache = set()
    candidate._budgeted_commit_tree_cache = set()
    original_budgeted_reader = candidate.read_file_streaming_with_budget

    def charge_tree_directory(commit_sha, directory, tree_budget, request_budget):
        cache_key = (commit_sha, directory)
        if cache_key in candidate._budgeted_tree_directory_cache:
            return
        tree_budget.consume()
        candidate._budgeted_tree_directory_cache.add(cache_key)
        candidate.budgeted_tree_gets.append(
            (commit_sha, directory, tree_budget, request_budget)
        )

    def read_file_streaming_with_budget(
        commit_sha,
        exact_path,
        *,
        tree_get_budget,
        request_budget=None,
    ):
        # Model the first immutable commit-to-tree resolution, every uncached
        # parent-directory Tree response, and the final blob GET.
        if request_budget is not None and commit_sha not in candidate._budgeted_commit_tree_cache:
            request_budget.consume()
            candidate._budgeted_commit_tree_cache.add(commit_sha)
        parts = exact_path.split("/")
        for index in range(len(parts)):
            directory = "/".join(parts[:index])
            charge_tree_directory(
                commit_sha,
                directory,
                tree_get_budget,
                request_budget,
            )
        return original_budgeted_reader(
            commit_sha,
            exact_path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    candidate.read_file_streaming_with_budget = read_file_streaming_with_budget

    def iter_file_entries(
        commit_sha,
        prefix,
        *,
        tree_get_budget=None,
        request_budget=None,
    ):
        # Model GitData's path-prefix descent, final directory walk and every
        # nested subtree response. The production adapter caches tree SHAs;
        # this fake uses exact directory paths as equivalent cache identities.
        if tree_get_budget is not None:
            candidate.budgeted_namespace_scopes.append(
                (commit_sha, prefix, tree_get_budget, request_budget)
            )
            # Exercise the per-namespace ceiling without constructing a huge
            # synthetic Git tree in the fixture.
            for index in range(candidate.namespace_inventory_gets_per_namespace):
                charge_tree_directory(
                    commit_sha,
                    f"{prefix}/budget-regression/{index}",
                    tree_get_budget,
                    request_budget,
                )
        prefix = prefix.rstrip("/")
        prefix_parts = prefix.split("/")
        if tree_get_budget is None:
            local_tree_budget = None
        elif (
            len(prefix_parts) >= 4
            and prefix_parts[:2] == ["memory", "v1"]
            and prefix_parts[2] in {"interactions", "artifacts"}
            and prefix_parts[3] == "chunks"
        ):
            local_tree_budget = tree_get_budget.child(
                MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
                purpose=f"{prefix_parts[2]} payload chunk namespace inventory",
            )
        elif prefix == PAYLOAD_LOCATION_DESCRIPTOR_DIRECTORY:
            local_tree_budget = tree_get_budget.child(
                MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
                purpose="v3 payload location descriptor inventory",
            )
        else:
            local_tree_budget = tree_get_budget

        candidate.budgeted_tree_entry_scans.append(
            (commit_sha, prefix, local_tree_budget, request_budget)
        )
        snapshot_paths = tuple(candidate.snapshots[commit_sha])
        for index in range(len(prefix_parts)):
            parent = "/".join(prefix_parts[:index])
            if local_tree_budget is not None:
                charge_tree_directory(
                    commit_sha,
                    parent,
                    local_tree_budget,
                    request_budget,
                )
            target = "/".join(prefix_parts[:index + 1])
            target_prefix = target + "/"
            if not any(path.startswith(target_prefix) for path in snapshot_paths):
                return

        if local_tree_budget is not None:
            charge_tree_directory(
                commit_sha,
                prefix,
                local_tree_budget,
                request_budget,
            )

        files = tuple(candidate.iter_paths(commit_sha, prefix))
        nested_directories = set()
        for exact_path in files:
            parts = exact_path.split("/")
            for depth in range(len(prefix_parts) + 1, len(parts)):
                nested_directories.add("/".join(parts[:depth]))
        for directory in sorted(nested_directories):
            if local_tree_budget is not None:
                charge_tree_directory(
                    commit_sha,
                    directory,
                    local_tree_budget,
                    request_budget,
                )

        for exact_path in files:
            raw = candidate.snapshots[commit_sha].get(exact_path)
            if raw is None:
                raise KeyError(exact_path)
            yield SimpleNamespace(
                commit_sha=commit_sha,
                path=exact_path,
                blob_sha=git_blob_sha(raw),
                size=len(raw),
            )

    def read_blob_entry(entry, *, request_budget=None):
        if request_budget is not None:
            request_budget.consume()
        # Model the real GitHub adapter's exact commit/path/blob identity and
        # declared-size checks before returning the in-memory blob bytes.
        commit_sha = getattr(entry, "commit_sha", None)
        exact_path = getattr(entry, "path", None)
        raw = candidate.snapshots[commit_sha].get(exact_path)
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


def _shared_get_budgets():
    api_budget = GitHubGetRequestBudget(
        limit=800,
        purpose="synthetic v3 writer regression",
    )
    tree_budget = GitTreeRequestBudget(
        limit=800,
        purpose="synthetic v3 writer regression",
        parent=api_budget,
    )
    return tree_budget, api_budget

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


def test_v3_store_does_not_schema_project_chunk_before_manifest_sha_verification(monkeypatch) -> None:
    original_projector = v3_store_module._CanonicalInteractionEntriesProjector
    observed_chunks = []

    class ObservedProjector(original_projector):
        def feed(self, chunk: bytes) -> None:
            observed_chunks.append(chunk)
            super().feed(chunk)

    monkeypatch.setattr(
        v3_store_module,
        "_CanonicalInteractionEntriesProjector",
        ObservedProjector,
    )
    record, additional = _chunked_interaction_from_entries(
        sample_interaction()["entries"]
    )
    port = _candidate_port()
    original_head = port.head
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


def test_v3_writer_rejects_event_ledger_pair_subclasses_at_construction():
    port = _candidate_port()
    tree_budget, api_budget = _shared_get_budgets()
    writer = EventLedgerV3IndexWriter.empty_for_commit(
        port,
        HEAD_1,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    pair = writer._pair

    class ForgedEventLedgerPair(EventLedgerIndexPair):
        pass

    forged = ForgedEventLedgerPair(
        pair.ordered,
        pair.event_ids,
        pair.event_digests,
        pair.payload_chunks,
        commit_sha=HEAD_1,
        root_sha=pair.root_sha,
    )

    with pytest.raises(
        EventLedgerV3WriterError,
        match="exact built-in EventLedger index pair",
    ):
        EventLedgerV3IndexWriter(forged)


def test_v3_writer_revalidates_mutated_pair_snapshot_before_direct_reads():
    port = _candidate_port()
    tree_budget, api_budget = _shared_get_budgets()
    writer = EventLedgerV3IndexWriter.empty_for_commit(
        port,
        HEAD_1,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    pair = writer._pair
    reads_before = len(port.read_paths)

    # A caller-supplied tree replacement must be rejected before direct reads.
    original_ordered = pair.ordered
    pair.ordered = object()
    with pytest.raises(
        EventLedgerV3WriterError,
        match="not bound to one exact built-in EventLedger snapshot",
    ):
        writer.location_descriptor_sha256(
            "interactions",
            content_digest(b"synthetic payload chunk"),
        )
    pair.ordered = original_ordered

    # An instance-level shadow validator is independently rejected before it
    # can suppress the pair's built-in snapshot check.
    pair._validate_snapshot_binding = lambda: None
    with pytest.raises(
        EventLedgerV3WriterError,
        match="shadows a built-in method or property",
    ):
        writer.location_descriptor_sha256(
            "interactions",
            content_digest(b"synthetic payload chunk"),
        )
    assert len(port.read_paths) == reads_before


def test_v3_writer_rejects_pair_substitution_after_construction():
    port = _candidate_port()
    tree_budget, api_budget = _shared_get_budgets()
    writer = EventLedgerV3IndexWriter.empty_for_commit(
        port,
        HEAD_1,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    pair = writer._pair

    class ForgedEventLedgerPair(EventLedgerIndexPair):
        pass

    writer._pair = ForgedEventLedgerPair(
        pair.ordered,
        pair.event_ids,
        pair.event_digests,
        pair.payload_chunks,
        commit_sha=HEAD_1,
        root_sha=pair.root_sha,
    )

    with pytest.raises(
        EventLedgerV3WriterError,
        match="exact built-in EventLedger index pair",
    ):
        _ = writer.event_count


def test_v3_writer_rejects_pair_instance_shadowing_snapshot_validator():
    port = _candidate_port()
    tree_budget, api_budget = _shared_get_budgets()
    writer = EventLedgerV3IndexWriter.empty_for_commit(
        port,
        HEAD_1,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    writer._pair._validate_snapshot_binding = lambda: None

    with pytest.raises(
        EventLedgerV3WriterError,
        match="EventLedger pair shadows a built-in method or property",
    ):
        _ = writer.event_count


def test_v3_writer_rejects_shadowing_its_own_snapshot_validator():
    port = _candidate_port()
    tree_budget, api_budget = _shared_get_budgets()
    writer = EventLedgerV3IndexWriter.empty_for_commit(
        port,
        HEAD_1,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    writer._validate_pair = lambda: None
    writer._pair.ordered.get = lambda *_args, **_kwargs: "sha256:" + "f" * 64

    with pytest.raises(
        EventLedgerV3WriterError,
        match="writer shadows a built-in method or property",
    ):
        _ = writer.tail_event_sha256


def test_v3_writer_rejects_subclassed_writer_instances():
    class ForgedWriter(EventLedgerV3IndexWriter):
        pass

    port = _candidate_port()
    tree_budget, api_budget = _shared_get_budgets()
    pair_writer = EventLedgerV3IndexWriter.empty_for_commit(
        port,
        HEAD_1,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    with pytest.raises(
        EventLedgerV3WriterError,
        match="exact built-in writer instance",
    ):
        ForgedWriter(pair_writer._pair)


def test_v3_writer_rejects_bplus_instance_shadowing_direct_get():
    port = _candidate_port()
    tree_budget, api_budget = _shared_get_budgets()
    writer = EventLedgerV3IndexWriter.empty_for_commit(
        port,
        HEAD_1,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    writer._pair.ordered.get = lambda *_args, **_kwargs: "sha256:" + "f" * 64

    with pytest.raises(
        EventLedgerV3WriterError,
        match="EventLedger B\\+ tree shadows a built-in method or property",
    ):
        _ = writer.tail_event_sha256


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
    tree_budget, api_budget = _shared_get_budgets()
    writer = EventLedgerV3IndexWriter.empty_for_commit(
        port,
        HEAD_1,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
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
        tree_budget, api_budget = _shared_get_budgets()
        _load_v3_writer(
            store,
            corrupted_head,
            catalogue,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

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
    tree_budget, api_budget = _shared_get_budgets()
    first_writer = _load_v3_writer(
        store,
        first.commit_sha,
        first_catalogue,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    assert first_writer.penultimate_event_sha256 is None

    second = store.append_record_v3(
        **_append_args("penultimate-event-two", record, chunks)
    )
    second_snapshot = port.snapshots[second.commit_sha]
    second_catalogue = json.loads(second_snapshot["memory/v1/catalogue/current.json"])
    tree_budget, api_budget = _shared_get_budgets()
    second_writer = _load_v3_writer(
        store,
        second.commit_sha,
        second_catalogue,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    assert second_writer.penultimate_event_sha256 == first.event_sha256


def _append_args(event_id, record, additional_objects=None):
    return {
        "record": record,
        "record_kind": "interaction_record",
        "event_id": event_id,
        "actor_type": "user",
        "actor_id": "synthetic-owner",
        "created_at": "2026-12-11T12:00:00Z",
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
    tree_budget, api_budget = _shared_get_budgets()
    writer = EventLedgerV3IndexWriter.empty_for_commit(
        port,
        base_head,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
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

        def commit_files(
            self,
            updates,
            *,
            expected_head,
            message,
            branch=BRANCH,
            request_budget=None,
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
                request_budget=request_budget,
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
        pytest.param(b'[{"entry_type":"decision"},]', id="trailing-comma"),
        pytest.param(b'[{"entry_type":"decision"}]trailing', id="trailing-data"),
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

    from sfra_memory.event_ledger_v3_store import _prepare_payload

    prepared = _prepare_payload(SimpleNamespace(port=ExactReadPort()), HEAD_1, IndexedWriter(),
                                "interaction_record", record, None)

    assert prepared.manifest is not None
    assert prepared.has_decisions is False
    assert {ref.chunk_sha256 for ref in prepared.location_refs} == set(descriptors)
    assert prepared.updates == {}


def test_v3_writer_normalizes_catalogue_index_preflight_read_errors(monkeypatch):
    port = _candidate_port()
    tree_budget, api_budget = _shared_get_budgets()
    writer = EventLedgerV3IndexWriter.empty_for_commit(
        port,
        HEAD_1,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    payload_root_path = event_ledger_node_path(writer._pair.payload_chunks.root.sha256)
    original_reader = port.read_file_streaming_with_budget

    def fail_lookup_read(
        commit_sha,
        exact_path,
        *,
        tree_get_budget,
        request_budget=None,
    ):
        if exact_path == payload_root_path:
            raise CatalogueIndexError("synthetic payload map read failure")
        return original_reader(
            commit_sha,
            exact_path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    # Simulate the immutable read failing at the port boundary. Do not shadow
    # the protected B+ tree's built-in get() method; that is blocked by design.
    monkeypatch.setattr(port, "read_file_streaming_with_budget", fail_lookup_read)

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


def test_v3_writer_bootstraps_from_an_exact_empty_v2_ledger_root():
    port = _candidate_port()
    store = MemoryStore(port)
    catalogue = json.loads(
        port.read_file(HEAD_1, "memory/v1/catalogue/current.json")
    )

    tree_budget, api_budget = _shared_get_budgets()
    writer = _load_v3_writer(
        store,
        HEAD_1,
        catalogue,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    assert writer.commit_sha == HEAD_1
    assert writer.event_count == 0
    assert writer.payload_chunk_count == 0
    assert writer.root_sha256 is None


def test_v3_writer_bootstraps_from_a_verified_empty_legacy_ledger_without_v2_head() -> None:
    port = _candidate_port()
    snapshot = port.snapshots[HEAD_1]
    empty_v2_head = json.loads(snapshot.pop(EVENT_LEDGER_HEAD_PATH))
    snapshot.pop(empty_v2_head["root_path"], None)
    for exact_path in tuple(snapshot):
        if exact_path.startswith(v3_store_module.EVENT_LEDGER_NODE_PATH_PREFIX):
            del snapshot[exact_path]

    store = MemoryStore(port)
    catalogue = json.loads(
        port.read_file(HEAD_1, "memory/v1/catalogue/current.json")
    )
    tree_budget, api_budget = _shared_get_budgets()

    writer = _load_v3_writer(
        store,
        HEAD_1,
        catalogue,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    assert writer.commit_sha == HEAD_1
    assert writer.event_count == 0
    assert writer.payload_chunk_count == 0
    assert writer.root_sha256 is None
    assert port.commits == 0
    assert len(port.budgeted_namespace_scopes) == 8
    assert all(scope[2].parent is tree_budget for scope in port.budgeted_namespace_scopes)
    assert all(scope[3] is api_budget for scope in port.budgeted_namespace_scopes)



@pytest.mark.parametrize(
    "orphan_namespace",
    [
        "index_node",
        "root_descriptor",
        "event_record",
        "event_payload_object",
        "legacy_event",
        "interaction_chunk",
        "artifact_chunk",
        "location_descriptor",
    ],
)
def test_v3_writer_rejects_orphan_files_behind_an_empty_v2_ledger(
    orphan_namespace: str,
) -> None:
    port = _candidate_port()
    store = MemoryStore(port)
    catalogue = json.loads(
        port.read_file(HEAD_1, "memory/v1/catalogue/current.json")
    )
    orphan_bytes = canonical_json_bytes({"orphan_namespace": orphan_namespace})
    orphan_sha = content_digest(orphan_bytes)
    paths = {
        "index_node": event_ledger_node_path(orphan_sha),
        "root_descriptor": event_ledger_root_path(orphan_sha),
        "event_record": event_record_path(orphan_sha),
        "event_payload_object": event_payload_object_path(orphan_sha),
        "legacy_event": "memory/v1/events/orphan.json",
        "interaction_chunk": payload_chunk_path(
            "interactions",
            orphan_sha,
            SHA256_PREFIX_2_V1,
        ),
        "artifact_chunk": payload_chunk_path(
            "artifacts",
            orphan_sha,
            SHA256_PREFIX_2_V1,
        ),
        "location_descriptor": payload_chunk_location_object_path(orphan_sha),
    }
    port.snapshots[HEAD_1][paths[orphan_namespace]] = orphan_bytes
    tree_budget, api_budget = _shared_get_budgets()

    with pytest.raises(
        MemoryStoreError,
        match="empty candidate EventLedger bootstrap namespace",
    ):
        _load_v3_writer(
            store,
            HEAD_1,
            catalogue,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert port.head == HEAD_1
    assert port.commits == 0



@pytest.mark.parametrize(
    "orphan_namespace",
    [
        "index_node",
        "root_descriptor",
        "event_record",
        "event_payload_object",
        "legacy_event",
        "interaction_chunk",
        "artifact_chunk",
        "location_descriptor",
    ],
)
def test_v3_writer_rejects_orphan_files_before_bootstrap_when_ledger_head_is_absent(
    orphan_namespace: str,
) -> None:
    port = _candidate_port()
    snapshot = port.snapshots[HEAD_1]
    empty_v2_head = json.loads(snapshot.pop(EVENT_LEDGER_HEAD_PATH))
    snapshot.pop(empty_v2_head["root_path"], None)
    for path in tuple(snapshot):
        if path.startswith(v3_store_module.EVENT_LEDGER_NODE_PATH_PREFIX):
            del snapshot[path]

    catalogue = json.loads(
        port.read_file(HEAD_1, "memory/v1/catalogue/current.json")
    )
    orphan_bytes = canonical_json_bytes({"orphan_namespace": orphan_namespace})
    orphan_sha = content_digest(orphan_bytes)
    paths = {
        "index_node": event_ledger_node_path(orphan_sha),
        "root_descriptor": event_ledger_root_path(orphan_sha),
        "event_record": event_record_path(orphan_sha),
        "event_payload_object": event_payload_object_path(orphan_sha),
        "legacy_event": "memory/v1/events/orphan.json",
        "interaction_chunk": payload_chunk_path(
            "interactions",
            orphan_sha,
            SHA256_PREFIX_2_V1,
        ),
        "artifact_chunk": payload_chunk_path(
            "artifacts",
            orphan_sha,
            SHA256_PREFIX_2_V1,
        ),
        "location_descriptor": payload_chunk_location_object_path(orphan_sha),
    }
    snapshot[paths[orphan_namespace]] = orphan_bytes
    tree_budget, api_budget = _shared_get_budgets()
    store = MemoryStore(port)

    with pytest.raises(
        MemoryStoreError,
        match="empty candidate EventLedger bootstrap namespace",
    ):
        _load_v3_writer(
            store,
            HEAD_1,
            catalogue,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert port.head == HEAD_1
    assert port.commits == 0

def test_v3_writer_rejects_an_empty_head_that_points_to_a_nonempty_v2_root():
    port = _candidate_port()
    store = MemoryStore(port)
    snapshot = port.snapshots[HEAD_1]
    catalogue = json.loads(snapshot["memory/v1/catalogue/current.json"])
    tree_budget, api_budget = _shared_get_budgets()
    writer = EventLedgerV3IndexWriter.empty_for_commit(
        port,
        HEAD_1,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    event_sha = content_digest(b"synthetic event indexed behind an empty HEAD")
    assert writer.append_event("hidden-event", event_sha) is True

    # Keep HEAD metadata empty while pointing it at a structurally valid,
    # non-empty V2 root. The loader must reject from root metadata alone,
    # before trying to read any of the declared event-index nodes.
    root_bytes = writer._pair.root_descriptor()
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    snapshot[root_path] = root_bytes
    snapshot[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "event_count": 0,
        "event_id_key": None,
        "event_sha256": None,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": None,
        "root_path": root_path,
        "root_sha256": root_sha,
        "schema_version": 2,
        "sequence": 0,
    })

    with pytest.raises(
        MemoryStoreError,
        match="candidate EventLedger v2 indexes are not completely empty",
    ):
        tree_budget, api_budget = _shared_get_budgets()
        _load_v3_writer(
            store,
            HEAD_1,
            catalogue,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )


def test_v3_store_routes_every_exact_path_and_namespace_walk_through_one_shared_get_budget() -> None:
    port = _candidate_port()
    record, chunks = _chunked_interaction()
    result = MemoryStore(port).append_record_v3(
        **_append_args("store-v3-shared-budget", record, chunks)
    )

    assert result.sequence == 1
    assert port.commits == 1
    assert len(port.budgeted_branch_head_reads) == 1
    assert len(port.budgeted_reads) == len(port.read_paths)
    assert len(port.budgeted_tree_entry_scans) == 8
    assert len(port.budgeted_tree_gets) > len(port.budgeted_tree_entry_scans)

    tree_budgets = {id(item[2]): item[2] for item in port.budgeted_reads}
    api_budgets = {id(item[3]): item[3] for item in port.budgeted_reads}
    scan_budgets = {id(item[2]): item[2] for item in port.budgeted_tree_entry_scans}
    api_budgets.update({id(item[3]): item[3] for item in port.budgeted_tree_entry_scans})
    api_budgets.update({id(item[3]): item[3] for item in port.budgeted_tree_gets})
    assert len(tree_budgets) == 1
    assert len(api_budgets) == 1
    tree_budget = next(iter(tree_budgets.values()))
    api_budget = next(iter(api_budgets.values()))
    assert tree_budget.parent is api_budget
    assert port.budgeted_branch_head_reads[0][1] is api_budget
    assert all(
        tree is tree_budget and api is api_budget
        for _commit, _path, tree, api in port.budgeted_reads
    )
    def descends_from(scope, ancestor):
        current = scope
        while current is not None:
            if current is ancestor:
                return True
            current = current.parent
        return False

    assert all(
        descends_from(tree, tree_budget) and api is api_budget
        for _commit, _prefix, tree, api in port.budgeted_tree_entry_scans
    )
    assert all(
        descends_from(tree, tree_budget) and api is api_budget
        for _commit, _directory, tree, api in port.budgeted_tree_gets
    )
    assert len(port.budgeted_namespace_scopes) == 8
    assert all(
        tree.parent is tree_budget and tree.limit == 128 and api is api_budget
        for _commit, _prefix, tree, api in port.budgeted_namespace_scopes
    )
    assert tree_budget.used == len(port.budgeted_tree_gets)
    assert api_budget.used == 2 + len(port.budgeted_reads) + len(port.budgeted_tree_gets)
    assert api_budget.used <= api_budget.limit
    assert tree_budget.used <= tree_budget.limit

    child_budgets = [budget for budget in scan_budgets.values() if budget is not tree_budget]
    assert len(child_budgets) == 8
    assert all(descends_from(budget, tree_budget) and budget.used <= budget.limit for budget in child_budgets)

    budgeted_paths = {path for _commit_sha, path, _tree, _api in port.budgeted_reads}
    assert "memory/v1/schemas/interaction-record.schema.json" in budgeted_paths
    assert "memory/v1/catalogue/current.json" in budgeted_paths
    assert EVENT_LEDGER_HEAD_PATH in budgeted_paths
    assert any(path.startswith("memory/v1/ledger/") and path.endswith(".json") for path in budgeted_paths)
    assert any(path.startswith("memory/v1/ledger/v3/payload-chunk-locations/") for path in budgeted_paths)


def test_v3_empty_ledger_namespace_inventory_fails_closed_at_its_per_walk_tree_get_cap() -> None:
    port = _candidate_port()
    port.namespace_inventory_gets_per_namespace = 129
    store = MemoryStore(port)
    ledger_head = json.loads(
        port.read_file(HEAD_1, EVENT_LEDGER_HEAD_PATH).decode("utf-8")
    )
    root_bytes = port.read_file(HEAD_1, ledger_head["root_path"])
    pair = EventLedgerIndexPair.from_root_descriptor(
        port,
        HEAD_1,
        root_bytes,
    )
    api_budget = GitHubGetRequestBudget(
        limit=800,
        purpose="direct per-namespace budget regression",
    )
    tree_budget = GitTreeRequestBudget(
        limit=800,
        purpose="shared empty-ledger namespace append budget",
        parent=api_budget,
    )

    with pytest.raises(
        MemoryStoreError,
        match="empty candidate EventLedger bootstrap namespace inventory is invalid",
    ):
        v3_store_module._verify_empty_ledger_namespace_inventory(
            store,
            HEAD_1,
            pair,
            ledger_head["root_path"],
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert port.commits == 0
    assert len(port.budgeted_namespace_scopes) == 1
    _commit, _prefix, namespace_budget, observed_api = port.budgeted_namespace_scopes[0]
    assert namespace_budget.limit == v3_store_module.MAX_EMPTY_LEDGER_NAMESPACE_INVENTORY_TREE_GETS
    assert namespace_budget.used == namespace_budget.limit == 128
    assert namespace_budget.parent is tree_budget
    assert tree_budget.used == 128
    assert observed_api is api_budget
    assert api_budget.used >= tree_budget.used
    assert api_budget.used <= api_budget.limit


def test_v3_store_rejects_network_candidate_without_budgeted_reader_before_branch_or_file_reads() -> None:
    port = _candidate_port()
    port.network_backed = True
    port.read_file_streaming_with_budget = None
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="network-backed candidate v3 writes require read_file_streaming_with_budget",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args("store-v3-no-budgeted-reader", sample_interaction(), {})
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.budgeted_branch_head_reads == []
    assert port.read_paths == []
    assert port.budgeted_reads == []


@pytest.mark.parametrize(
    ("network_marker", "is_network_marker"),
    [
        (False, 1),
        (False, "false"),
        (0, False),
    ],
)
def test_v3_store_malformed_network_markers_fail_closed_before_unbudgeted_io(
    network_marker: object,
    is_network_marker: object,
) -> None:
    port = _candidate_port()
    port.network_backed = network_marker
    port.is_network_backed = is_network_marker
    port.read_file_streaming_with_budget = None
    port.branch_head_with_budget = None
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="network-backed candidate v3 writes require read_file_streaming_with_budget",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args("store-v3-malformed-network-marker", sample_interaction(), {})
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.budgeted_branch_head_reads == []
    assert port.read_paths == []
    assert port.budgeted_reads == []


@pytest.mark.parametrize(
    ("network_marker", "is_network_marker"),
    [
        (False, 1),
        (False, "false"),
        (0, False),
    ],
)
def test_v3_exact_path_read_rejects_malformed_markers_before_local_fallback(
    network_marker: object,
    is_network_marker: object,
) -> None:
    port = _candidate_port()
    port.network_backed = network_marker
    port.is_network_backed = is_network_marker
    port.read_file_streaming_with_budget = None
    port.branch_head_with_budget = None

    with pytest.raises(
        MemoryStoreError,
        match="network-backed candidate v3 exact-path reads require the shared Tree/API GET budget pair",
    ):
        v3_store_module._read_exact(
            MemoryStore(port),
            HEAD_1,
            "memory/v1/synthetic/exact-read.bin",
        )

    assert port.read_paths == []
    assert port.budgeted_reads == []


@pytest.mark.parametrize(
    ("network_marker", "is_network_marker"),
    [
        (False, 1),
        (False, "false"),
        (0, False),
    ],
)
def test_v3_empty_ledger_inventory_rejects_malformed_markers_before_scan(
    network_marker: object,
    is_network_marker: object,
) -> None:
    port = _candidate_port()
    port.network_backed = network_marker
    port.is_network_backed = is_network_marker
    inventory_calls = []
    original_iter_entries = port.iter_file_entries

    def tracked_iter_entries(*args, **kwargs):
        inventory_calls.append((args, kwargs))
        return original_iter_entries(*args, **kwargs)

    port.iter_file_entries = tracked_iter_entries

    with pytest.raises(
        MemoryStoreError,
        match="network-backed empty EventLedger namespace inventory requires the shared Tree/API GET budget pair",
    ):
        v3_store_module._verify_empty_ledger_namespace_inventory(
            MemoryStore(port),
            HEAD_1,
            None,
            None,
        )

    assert inventory_calls == []
    assert port.read_paths == []
    assert port.budgeted_reads == []


def test_v3_store_rejects_budgeted_reader_without_budgeted_branch_head_before_io() -> None:
    port = _candidate_port()
    port.branch_head_with_budget = None
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="budgeted candidate v3 writes require branch_head_with_budget",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args("store-v3-no-budgeted-branch-head", sample_interaction(), {})
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.budgeted_branch_head_reads == []
    assert port.read_paths == []
    assert port.budgeted_reads == []



def test_v3_empty_ledger_namespace_inventory_fails_closed_when_shared_tree_budget_is_exhausted():
    port = _candidate_port()
    store = MemoryStore(port)
    ledger_head = json.loads(
        port.read_file(HEAD_1, EVENT_LEDGER_HEAD_PATH).decode("utf-8")
    )
    root_bytes = port.read_file(HEAD_1, ledger_head["root_path"])
    pair = EventLedgerIndexPair.from_root_descriptor(
        port,
        HEAD_1,
        root_bytes,
    )
    api_budget = GitHubGetRequestBudget(
        limit=16,
        purpose="direct empty-ledger namespace budget regression",
    )
    tree_budget = GitTreeRequestBudget(
        limit=1,
        purpose="single Tree GET for empty-ledger namespace regression",
        parent=api_budget,
    )

    with pytest.raises(
        MemoryStoreError,
        match="empty candidate EventLedger bootstrap namespace inventory is invalid",
    ):
        v3_store_module._verify_empty_ledger_namespace_inventory(
            store,
            HEAD_1,
            pair,
            ledger_head["root_path"],
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert tree_budget.used == 1
    assert api_budget.used == 1
    assert port.commits == 0


def test_v3_store_rejects_branch_budget_only_adapter_before_any_reads() -> None:
    port = _candidate_port()
    port.read_file_streaming_with_budget = None
    original_head = port.head
    assert callable(port.branch_head_with_budget)

    with pytest.raises(
        MemoryStoreError,
        match="network-backed candidate v3 writes require read_file_streaming_with_budget",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args("store-v3-branch-budget-reader-required", sample_interaction(), {})
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.read_paths == []
    assert port.budgeted_reads == []
    assert port.budgeted_branch_head_reads == []



def test_v3_writer_uses_canonical_classifier_for_unmarked_tree_blob_ports_before_io() -> None:
    port = _candidate_port()
    port.network_backed = None
    port.is_network_backed = None
    port.read_file_streaming_with_budget = None
    port.branch_head_with_budget = None
    original_head = port.head

    # _candidate_port exposes both immutable Tree enumeration and blob
    # hydration. Without an explicit local marker, either is sufficient to
    # require the network-backed writer's shared API budget path.
    with pytest.raises(
        MemoryStoreError,
        match="network-backed candidate v3 writes require read_file_streaming_with_budget",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args("store-v3-unmarked-tree-blob-adapter", sample_interaction(), {})
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.read_paths == []
    assert port.budgeted_reads == []
    assert port.budgeted_branch_head_reads == []


def test_v3_exact_path_reader_normalizes_local_fallback_capability_getter_failure() -> None:
    delegate = _candidate_port()

    class UnreadableFallbackReadPort:
        network_backed = False

        def __getattr__(self, name):
            if name == "read_file_streaming_with_budget":
                return None
            if name == "read_file_streaming":
                raise RuntimeError("untrusted local streaming-reader capability getter")
            return getattr(delegate, name)

    store = MemoryStore(UnreadableFallbackReadPort())
    with pytest.raises(
        MemoryStoreError,
        match="candidate v3 exact-path read failed",
    ) as exc:
        v3_store_module._read_exact(
            store,
            HEAD_1,
            v3_store_module._CATALOGUE_PATH,
        )

    assert "untrusted " not in str(exc.value)
    assert delegate.read_paths == []
    assert delegate.budgeted_reads == []


def test_v3_store_normalizes_unreadable_candidate_write_capability_before_io():
    delegate = _candidate_port()
    calls = []

    class UnreadableCandidateCapabilityPort:
        @property
        def candidate_v3_write_enabled(self):
            raise RuntimeError("untrusted candidate capability getter")

        def __getattr__(self, name):
            value = getattr(delegate, name)
            if callable(value):
                def tracked(*args, **kwargs):
                    calls.append(name)
                    return value(*args, **kwargs)
                return tracked
            return value

    with pytest.raises(
        MemoryStoreError,
        match="candidate v3 adapter capability lookup failed",
    ) as exc:
        MemoryStore(UnreadableCandidateCapabilityPort()).append_record_v3(
            **_append_args(
                "store-v3-unreadable-candidate-capability",
                sample_interaction(),
                {},
            )
        )

    assert "untrusted " not in str(exc.value)
    assert calls == []
    assert delegate.commits == 0

def test_v3_local_append_skips_all_unused_network_getters_and_keeps_inventory_readers() -> None:
    delegate = _candidate_port()

    class ExplicitLocalPortWithUnavailableNetworkGetters:
        network_backed = False

        def __init__(self) -> None:
            self.budgeted_getter_reads = 0
            self.branch_budgeted_getter_reads = 0
            self.streaming_getter_reads = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_getter_reads += 1
            raise AssertionError("explicit local V3 append must skip budgeted reader")

        @property
        def branch_head_with_budget(self):
            self.branch_budgeted_getter_reads += 1
            raise AssertionError("explicit local V3 append must skip budgeted branch head")

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            raise AssertionError("optional local streaming reader must fall back")

        def branch_head(self, branch=BRANCH):
            return delegate.branch_head(branch)

        def read_file(self, commit_sha, exact_path):
            return delegate.read_file(commit_sha, exact_path)

        def iter_file_entries(self, *args, **kwargs):
            return delegate.iter_file_entries(*args, **kwargs)

        def read_blob_entry(self, *args, **kwargs):
            return delegate.read_blob_entry(*args, **kwargs)

        def commit_files(self, *args, **kwargs):
            return delegate.commit_files(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = ExplicitLocalPortWithUnavailableNetworkGetters()
    record, chunks = _chunked_interaction()
    result = MemoryStore(port).append_record_v3(
        **_append_args("store-v3-local-skip-unused-network-getters", record, chunks)
    )

    assert result.sequence == 1
    assert delegate.commits == 1
    assert delegate.read_paths
    assert delegate.budgeted_getter_reads == 0
    assert delegate.branch_budgeted_getter_reads == 0
    assert delegate.streaming_getter_reads == 1


def test_v3_local_append_skips_unused_budgeted_getter_and_falls_back_from_streaming() -> None:
    delegate = _candidate_port()

    class ExplicitLocalPortWithUnavailableOptionalReaders:
        network_backed = False

        def __init__(self) -> None:
            self.budgeted_getter_reads = 0
            self.streaming_getter_reads = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_getter_reads += 1
            raise AssertionError("explicit local V3 append must skip budgeted reader")

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            raise AssertionError("optional local streaming reader must fall back")

        def branch_head(self, branch=BRANCH):
            return delegate.branch_head(branch)

        def read_file(self, commit_sha, exact_path):
            return delegate.read_file(commit_sha, exact_path)

        def commit_files(self, *args, **kwargs):
            return delegate.commit_files(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = ExplicitLocalPortWithUnavailableOptionalReaders()
    record, chunks = _chunked_interaction()
    result = MemoryStore(port).append_record_v3(
        **_append_args("store-v3-local-skip-unused-budget-reader", record, chunks)
    )

    assert result.sequence == 1
    assert delegate.commits == 1
    assert delegate.read_paths
    assert port.budgeted_getter_reads == 0
    assert port.streaming_getter_reads == 1


@pytest.mark.parametrize("read_mode", ["direct", "streaming", "budgeted"])
def test_v3_exact_path_reader_rejects_hostile_bytes_before_any_bytes_method(
    read_mode: str,
) -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __bool__(self):
            raise AssertionError("caller-defined __bool__ must not run")

        def decode(self, *args, **kwargs):
            raise AssertionError("caller-defined decode must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined __eq__ must not run")

    port = _candidate_port()
    hostile = HostileBytes(b"x")
    kwargs = {}

    if read_mode == "direct":
        port.read_file_streaming = None
        port.read_file = lambda _commit_sha, _path: hostile
    elif read_mode == "streaming":
        port.read_file_streaming = lambda _commit_sha, _path: hostile
    else:
        def hostile_budgeted_read(
            _commit_sha,
            _path,
            *,
            tree_get_budget,
            request_budget,
        ):
            tree_get_budget.consume()
            return hostile

        port.read_file_streaming_with_budget = hostile_budgeted_read
        api_budget = GitHubGetRequestBudget(
            limit=8,
            purpose="hostile exact-byte V3 budgeted read regression",
        )
        tree_budget = GitTreeRequestBudget(
            limit=8,
            purpose="hostile exact-byte V3 budgeted read regression",
            parent=api_budget,
        )
        kwargs = {
            "tree_get_budget": tree_budget,
            "request_budget": api_budget,
        }

    with pytest.raises(
        MemoryStoreError,
        match="candidate v3 exact-path read did not return exact bytes",
    ):
        v3_store_module._read_exact(
            MemoryStore(port),
            HEAD_1,
            v3_store_module._CATALOGUE_PATH,
            **kwargs,
        )


@pytest.mark.parametrize("network_backed", [False, True])
def test_v3_append_rejects_noncanonical_branch_head_before_any_file_read(
    network_backed: bool,
) -> None:
    delegate = _candidate_port()
    if network_backed:
        delegate.network_backed = True

        def invalid_budgeted_head(_branch, *, request_budget):
            request_budget.consume()
            return "A" * 40

        delegate.branch_head_with_budget = invalid_budgeted_head
        port = delegate
    else:
        class ExplicitLocalPort:
            network_backed = False
            read_file_streaming_with_budget = None
            branch_head_with_budget = None
            iter_file_entries = None
            read_blob_entry = None

            def branch_head(self, _branch=BRANCH):
                return "A" * 40

            def read_file(self, commit_sha, exact_path):
                return delegate.read_file(commit_sha, exact_path)

            def read_file_streaming(self, commit_sha, exact_path):
                return delegate.read_file(commit_sha, exact_path)

            def commit_files(self, *args, **kwargs):
                return delegate.commit_files(*args, **kwargs)

            def __getattr__(self, name):
                return getattr(delegate, name)

        port = ExplicitLocalPort()

    before_head = delegate.head
    before_commits = delegate.commits
    record, chunks = _chunked_interaction()

    with pytest.raises(
        MemoryStoreError,
        match="candidate v3 branch-head read did not return an exact commit SHA",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args(
                "store-v3-invalid-branch-head-" + str(network_backed).lower(),
                record,
                chunks,
            )
        )

    assert delegate.read_paths == []
    assert delegate.head == before_head
    assert delegate.commits == before_commits
    assert delegate.budgeted_reads == []
    assert delegate.budgeted_branch_head_reads == []


def test_v3_exact_path_reader_classifies_from_the_captured_budgeted_reader() -> None:
    delegate = _candidate_port()

    class OneShotBudgetedReaderPort:
        def __init__(self) -> None:
            self.budgeted_reader_lookups = 0

        def __getattr__(self, name):
            if name in {"network_backed", "is_network_backed"}:
                raise AttributeError(name)
            if name == "read_file_streaming_with_budget":
                self.budgeted_reader_lookups += 1
                if self.budgeted_reader_lookups == 1:
                    return lambda *_args, **_kwargs: None
                return None
            if name in {"branch_head_with_budget", "iter_file_entries", "read_blob_entry"}:
                return None
            return getattr(delegate, name)

    port = OneShotBudgetedReaderPort()
    store = MemoryStore(port)

    with pytest.raises(
        MemoryStoreError,
        match="network-backed candidate v3 exact-path reads require the shared Tree/API GET budget pair",
    ):
        v3_store_module._read_exact(
            store,
            HEAD_1,
            v3_store_module._CATALOGUE_PATH,
        )

    assert port.budgeted_reader_lookups == 1
    assert delegate.read_paths == []
    assert delegate.budgeted_reads == []


def test_v3_writer_classifies_from_the_captured_branch_head_capability() -> None:
    delegate = _candidate_port()

    class OneShotBranchHeadPort:
        def __init__(self) -> None:
            self.branch_reader_lookups = 0

        def __getattr__(self, name):
            if name in {"network_backed", "is_network_backed"}:
                raise AttributeError(name)
            if name == "read_file_streaming_with_budget":
                return None
            if name == "branch_head_with_budget":
                self.branch_reader_lookups += 1
                if self.branch_reader_lookups == 1:
                    return delegate.branch_head_with_budget
                return None
            if name in {"iter_file_entries", "read_blob_entry"}:
                return None
            return getattr(delegate, name)

    port = OneShotBranchHeadPort()
    original_head = delegate.head

    with pytest.raises(
        MemoryStoreError,
        match="network-backed candidate v3 writes require read_file_streaming_with_budget",
    ):
        MemoryStore(port).append_record_v3(
            **_append_args("store-v3-one-shot-branch-budget-reader", sample_interaction(), {})
        )

    assert port.branch_reader_lookups == 1
    assert delegate.head == original_head
    assert delegate.commits == 0
    assert delegate.read_paths == []
    assert delegate.budgeted_reads == []
    assert delegate.budgeted_branch_head_reads == []


def test_v3_empty_inventory_classifies_from_the_captured_iterator() -> None:
    delegate = _candidate_port()

    class OneShotIteratorPort:
        def __init__(self) -> None:
            self.iterator_lookups = 0

        def __getattr__(self, name):
            if name in {"network_backed", "is_network_backed"}:
                raise AttributeError(name)
            if name in {"read_file_streaming_with_budget", "branch_head_with_budget", "read_blob_entry"}:
                return None
            if name == "iter_file_entries":
                self.iterator_lookups += 1
                if self.iterator_lookups == 1:
                    return delegate.iter_file_entries
                return None
            return getattr(delegate, name)

    port = OneShotIteratorPort()

    with pytest.raises(
        MemoryStoreError,
        match="network-backed empty EventLedger namespace inventory requires the shared Tree/API GET budget pair",
    ):
        v3_store_module._verify_empty_ledger_namespace_inventory(
            MemoryStore(port),
            HEAD_1,
            None,
            None,
        )

    assert port.iterator_lookups == 1
    assert delegate.read_paths == []
    assert delegate.commits == 0



def test_network_gitdata_classifier_short_circuits_after_first_capability() -> None:
    from sfra_memory.github_gitdata import is_network_backed_gitdata_port

    class ShortCircuitPort:
        def __getattr__(self, name):
            if name in {"network_backed", "is_network_backed"}:
                raise AttributeError(name)
            if name == "read_file_streaming_with_budget":
                return lambda *_args, **_kwargs: None
            raise AssertionError(
                f"later adapter descriptor must not be queried after network detection: {name}"
            )

    assert is_network_backed_gitdata_port(ShortCircuitPort()) is True



def test_network_gitdata_classifier_does_not_read_untrusted_class_attribute() -> None:
    from sfra_memory.github_gitdata import is_network_backed_gitdata_port

    class HostilePort:
        network_backed = True

        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be read")

    assert is_network_backed_gitdata_port(HostilePort()) is True



def test_v3_append_reuses_captured_budget_and_inventory_capabilities_across_reads() -> None:
    delegate = _candidate_port()

    class OneShotAppendPort:
        network_backed = True

        def __init__(self) -> None:
            self.budgeted_reader_lookups = 0
            self.branch_reader_lookups = 0
            self.iterator_lookups = 0
            self.blob_reader_lookups = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_reader_lookups += 1
            if self.budgeted_reader_lookups == 1:
                return delegate.read_file_streaming_with_budget
            return None

        @property
        def branch_head_with_budget(self):
            self.branch_reader_lookups += 1
            if self.branch_reader_lookups == 1:
                return delegate.branch_head_with_budget
            return None

        @property
        def iter_file_entries(self):
            self.iterator_lookups += 1
            if self.iterator_lookups == 1:
                return delegate.iter_file_entries
            return None

        @property
        def read_blob_entry(self):
            self.blob_reader_lookups += 1
            if self.blob_reader_lookups == 1:
                return delegate.read_blob_entry
            return None

        @property
        def read_file_streaming(self):
            raise AssertionError("budgeted append must not resolve the local streaming fallback")

        @property
        def read_file(self):
            raise AssertionError("budgeted append must not resolve the direct local fallback")

        @property
        def branch_head(self):
            raise AssertionError("budgeted append must not resolve the local branch-head fallback")

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = OneShotAppendPort()
    record, chunks = _chunked_interaction()
    result = MemoryStore(port).append_record_v3(
        **_append_args("store-v3-one-shot-captured-budgeted-reader", record, chunks)
    )

    assert result.sequence == 1
    assert delegate.commits == 1
    assert delegate.budgeted_reads
    assert delegate.budgeted_branch_head_reads
    assert port.budgeted_reader_lookups == 1
    assert port.branch_reader_lookups == 1
    assert port.iterator_lookups == 1
    assert port.blob_reader_lookups == 1


def test_v3_store_production_adapter_guard_does_not_read_untrusted_class_property() -> None:
    delegate = _candidate_port()

    class HostileClassPort:
        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be read")

        def __getattr__(self, name):
            if name == "candidate_v3_write_enabled":
                return False
            return getattr(delegate, name)

    with pytest.raises(
        MemoryStoreError,
        match="candidate v3 Store writes are disabled",
    ):
        MemoryStore(HostileClassPort()).append_record_v3(
            **_append_args(
                "store-v3-hostile-class-property",
                sample_interaction(),
                {},
            )
        )

    assert delegate.read_paths == []
    assert delegate.budgeted_reads == []
    assert delegate.commits == 0


def test_v3_empty_ledger_inventory_rejects_hostile_descriptor_before_field_access() -> None:
    delegate = _candidate_port()
    descriptor_accesses: list[str] = []

    class HostileEntry:
        def __getattribute__(self, name):
            if name in {"commit_sha", "path"}:
                descriptor_accesses.append(name)
                raise AssertionError("caller-defined descriptor field access must not run")
            return object.__getattribute__(self, name)

    class HostileInventoryPort:
        network_backed = False

        def __getattr__(self, name):
            if name == "iter_file_entries":
                def iter_file_entries(commit_sha, prefix, **_kwargs):
                    assert commit_sha == HEAD_1
                    yield HostileEntry()
                return iter_file_entries
            return getattr(delegate, name)

    with pytest.raises(
        MemoryStoreError,
        match="empty candidate EventLedger bootstrap namespace inventory is invalid",
    ):
        v3_store_module._verify_empty_ledger_namespace_inventory(
            MemoryStore(HostileInventoryPort()),
            HEAD_1,
            None,
            None,
        )

    assert descriptor_accesses == []
    assert delegate.read_paths == []
    assert delegate.budgeted_reads == []
    assert delegate.commits == 0




@pytest.mark.parametrize("failure_point", ["schema_check", "catalogue_validation"])
def test_v3_catalogue_schema_validation_normalizes_recursion_failures(
    monkeypatch,
    failure_point: str,
) -> None:
    if failure_point == "schema_check":
        def fail_schema_check(_schema):
            raise RecursionError("synthetic packaged catalogue schema recursion")

        monkeypatch.setattr(
            v3_store_module.Draft202012Validator,
            "check_schema",
            fail_schema_check,
        )
    else:
        def fail_catalogue_validation(self, _catalogue, *args, **kwargs):
            raise RecursionError("synthetic candidate catalogue recursion")

        monkeypatch.setattr(
            v3_store_module.Draft202012Validator,
            "validate",
            fail_catalogue_validation,
        )

    with pytest.raises(
        MemorySchemaError,
        match="catalogue failed validation against catalogue-v2.schema.json: RecursionError",
    ):
        v3_store_module._validate_catalogue({})






def test_v3_catalogue_schema_loader_rejects_duplicate_json_keys(monkeypatch) -> None:
    from sfra_memory.store import MemorySchemaError

    class SchemaResource:
        def read_text(self, *, encoding):
            assert encoding == "utf-8"
            return '{"type":"object","type":"array"}'

    class PackageResources:
        def joinpath(self, *_parts):
            return SchemaResource()

    monkeypatch.setattr(
        v3_store_module,
        "resource_files",
        lambda _package: PackageResources(),
    )
    with pytest.raises(
        MemorySchemaError,
        match="catalogue failed validation against catalogue-v2.schema.json: ValueError",
    ):
        v3_store_module._validate_catalogue({})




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






def test_v3_persisted_canonical_json_normalizes_serializer_recursion(monkeypatch) -> None:
    import sfra_memory.event_ledger_v3_store as v3_store_module
    from sfra_memory.store import MemoryStoreError

    def fail_serialization(_value):
        raise RecursionError("synthetic persisted object serialization recursion")

    monkeypatch.setattr(v3_store_module, "canonical_json_bytes", fail_serialization)
    with pytest.raises(
        MemoryStoreError,
        match="persisted EventLedger object exceeds canonical serialization bounds",
    ):
        v3_store_module._matches_persisted_canonical_json(
            {"format": "sfra.memory.event.v1"},
            b'{"format":"sfra.memory.event.v1"}',
            error_message="persisted EventLedger object exceeds canonical serialization bounds",
        )
