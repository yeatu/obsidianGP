import json
import sys

import pytest

import sfra_memory.reader as reader_module
from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.event_ledger import EVENT_LEDGER_HEAD_PATH, event_ledger_root_path
from sfra_memory.catalogue_index import (
    PersistentCatalogueIndexReader,
    build_catalogue_indexes,
    catalogue_index_node_path,
)
from sfra_memory.github_gitdata import GitHubGetRequestBudget, GitHubGitDataPort, GitTreeRequestBudget
from sfra_memory.payload_chunk_manifest import (
    PayloadChunkManifestPart,
    build_payload_chunk_manifest_v2,
)
from sfra_memory.payload_chunks import SHA256_PREFIX_2_V1, payload_chunk_path
from sfra_memory.reader import MemoryReadError, MemoryReader, _JsonArrayObjectProjector


BRANCH = "sfra-memory"
HEAD = "1" * 40
CATALOGUE = "memory/v1/catalogue/current.json"


class ReaderPort:
    def __init__(self, record):
        self.files = {}
        raw = canonical_json_bytes(record)
        digest = content_digest(raw)
        self.files[f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"] = raw
        self.files["memory/v1/schemas/interaction-record.schema.json"] = canonical_json_bytes({
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        "entries": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["entry_id", "entry_type", "created_at", "content"],
                "properties": {
                    "entry_id": {"type": "string", "minLength": 1},
                    "entry_type": {
                        "enum": [
                            "message", "summary", "decision", "open_question",
                            "intent", "constraint", "correction", "tool_event",
                            "attachment_ref"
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
                                    "pattern": "^sha256:[0-9a-f]{64}$"
                                },
                                "byte_size": {
                                    "type": ["integer", "null"],
                                    "minimum": 0
                                }
                            }
                        }
                    },
                    "tags": {"type": "array", "items": {"type": "string"}}
                }
            }
        }
    }
})
        self.files[CATALOGUE] = canonical_json_bytes({
            "format": "sfra.memory.catalogue.v1",
            "schema_version": 1,
            "generation": 1,
            "branch": BRANCH,
            "root": "memory/v1",
            "taxonomy": {
                "taxonomy_id": "sfra.core",
                "version": 1,
                "path": "memory/v1/taxonomy/core-v1.json",
                "sha256": None,
                "status": "draft",
            },
            "source_snapshots": [],
            "computation_artifacts": [],
            "knowledge_records": [],
            "interaction_records": [digest],
            "facet_assignments": [],
            "event_head": {
                "sequence": 1,
                "event_id": "reader-test",
                "event_sha256": "sha256:" + "b" * 64,
            },
            "updated_at": "2026-12-09T12:00:00Z",
        })

    def branch_head(self, branch=BRANCH):
        assert branch == BRANCH
        return HEAD

    def read_file(self, commit_sha, path):
        assert commit_sha == HEAD
        return self.files.get(path)


def sample_record():
    body = {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "session_id": "session-restored",
        "sequence": 1,
        "capture_mode": "full_transcript",
        "created_at": "2026-12-09T12:00:00Z",
        "participants": [{"participant_id": "owner", "role": "user"}],
        "entries": [
            {
                "entry_id": "turn-1",
                "entry_type": "message",
                "created_at": "2026-12-09T12:00:00Z",
                "speaker_id": "owner",
                "content": "We decided to retain the project history.",
                "content_format": "plain_text",
            },
            {
                "entry_id": "turn-2",
                "entry_type": "decision",
                "created_at": "2026-12-09T12:01:00Z",
                "speaker_id": "owner",
                "content": "Use GitHub as the durable store.",
                "content_format": "plain_text",
            },
        ],
        "summary": "Decision about durable memory.",
        "decisions": [],
        "open_questions": ["How should old context packs be retained?"],
        "intents": ["Continue the memory implementation"],
        "state": "open",
        "source_commit_sha": "a" * 40,
        "facet_assignments": [],
    }
    body["interaction_id"] = logical_record_id(body, "interaction_id")
    return body



@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            b'{"value":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}",
            id="excessive-nesting",
        ),
        pytest.param(
            b'{"value":' + b"9" * 5000 + b"}",
            id="integer-string-limit",
        ),
        pytest.param(
            b'{"value":1,"value":2}',
            id="duplicate-object-key",
        ),
    ],
)
def test_memory_reader_json_object_rejects_ambiguous_or_over_bound_json(raw: bytes) -> None:
    with pytest.raises(
        MemoryReadError,
        match="synthetic reader object is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        MemoryReader._json_object(raw, "synthetic reader object")



def _project_chunked_json_array(
    raw: bytes,
    *,
    chunk_size: int = 11,
    initial_item_count: int = 0,
) -> list[dict]:
    projected = []
    projector = _JsonArrayObjectProjector(
        projected.append,
        initial_item_count=initial_item_count,
    )
    for offset in range(0, len(raw), chunk_size):
        projector.feed(raw[offset:offset + chunk_size])
    projector.finish()
    return projected


def test_chunked_interaction_projector_enforces_depth_boundary_and_ignores_strings() -> None:
    maximum_array_depth = 61  # entries array depth 1, entry depth 2, nested arrays through depth 63
    accepted_entry = (
        b'{"text":"[[[[ brackets and } braces stay inside this string ]]]]","value":'
        + b"[" * maximum_array_depth
        + b"0"
        + b"]" * maximum_array_depth
        + b"}"
    )
    projected = _project_chunked_json_array(b"[" + accepted_entry + b"]")
    assert len(projected) == 1
    assert projected[0]["text"] == "[[[[ brackets and } braces stay inside this string ]]]]"

    excessive_depth = maximum_array_depth + 1
    rejected_entry = (
        b'{"value":'
        + b"[" * excessive_depth
        + b"0"
        + b"]" * excessive_depth
        + b"}"
    )
    with pytest.raises(
        MemoryReadError,
        match="interaction transcript payload exceeds the supported JSON nesting depth",
    ):
        _project_chunked_json_array(b"[" + rejected_entry + b"]")


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param(b'{"value":1,"value":2}', id="duplicate-object-key"),
        pytest.param(b'{"value":NaN}', id="nan-constant"),
        pytest.param(b'{"value":Infinity}', id="infinite-constant"),
        pytest.param(b'{"value":1e10000}', id="float-overflow"),
    ],
)
def test_chunked_interaction_projector_uses_strict_json_number_and_key_hooks(entry: bytes) -> None:
    with pytest.raises(MemoryReadError):
        _project_chunked_json_array(b"[" + entry + b"]")


def test_chunked_interaction_projector_enforces_writer_entry_and_item_limits(monkeypatch) -> None:
    monkeypatch.setattr(reader_module, "_MAX_READER_INTERACTION_ENTRIES", 2)
    monkeypatch.setattr(reader_module, "_MAX_READER_JSON_ITEMS", 100)
    assert _project_chunked_json_array(b"[{},{}]") == [{}, {}]
    with pytest.raises(
        MemoryReadError,
        match="interaction transcript exceeds the configured entry-count limit",
    ):
        _project_chunked_json_array(b"[{},{},{}]")

    monkeypatch.setattr(reader_module, "_MAX_READER_INTERACTION_ENTRIES", 100)
    monkeypatch.setattr(reader_module, "_MAX_READER_JSON_ITEMS", 3)
    assert _project_chunked_json_array(
        b'[{"x":0}]',
        initial_item_count=1,
    ) == [{"x": 0}]
    with pytest.raises(
        MemoryReadError,
        match="interaction transcript exceeds the configured JSON item-count limit",
    ):
        _project_chunked_json_array(
            b'[{"x":0}]',
            initial_item_count=2,
        )


def test_reader_interaction_item_count_excludes_only_chunk_manifest() -> None:
    record = {
        "format": "sfra.interaction-record.v1",
        "entries": [],
        "summary": {"value": "bounded"},
        "transcript_payload": {"parts": [{"sha256": "not-counted-by-record-preflight"}]},
    }
    assert reader_module._reader_interaction_item_count(
        record,
        exclude_transcript_manifest=True,
    ) == 4
    assert reader_module._reader_interaction_item_count(
        record,
        exclude_transcript_manifest=False,
    ) == 8

    monkeypatch_limit = reader_module._MAX_READER_JSON_ITEMS
    try:
        reader_module._MAX_READER_JSON_ITEMS = 7
        with pytest.raises(MemoryReadError):
            reader_module._reader_interaction_item_count(
                record,
                exclude_transcript_manifest=False,
            )
    finally:
        reader_module._MAX_READER_JSON_ITEMS = monkeypatch_limit



def test_chunked_interaction_projector_preflight_accepts_json_escapes_and_whitespace() -> None:
    value = {"escaped": 'quote: " and slash: \\', "nested": {"value": 1}}
    canonical = canonical_json_bytes(value)
    raw = (
        canonical
        .replace(b'{"escaped":', b'{ "escaped" : ')
        .replace(b',"nested":', b', \t\r\n "nested" : ')
        .replace(b'{"value":', b'{ "value" : ')
        .replace(b'}}', b' } }')
    )

    # The lexical preflight accepts valid JSON whitespace and escaped strings,
    # even though the persisted transcript itself must use canonical JSON.
    assert reader_module._preflight_reader_json_entry_item_edges(
        raw.decode("utf-8"),
        maximum_items=3,
    ) == 3
    assert _project_chunked_json_array(b"[" + canonical + b"]") == [value]

def test_chunked_interaction_projector_preflights_item_count_before_raw_decode(monkeypatch) -> None:
    import sfra_memory.reader as reader_module

    monkeypatch.setattr(reader_module, "_MAX_READER_JSON_ITEMS", 5)
    accepted = _project_chunked_json_array(
        b'[{"nested":{"items":[0]}}]',
        initial_item_count=1,
    )
    assert accepted == [{"nested": {"items": [0]}}]

    class DecoderMustNotRun:
        def raw_decode(self, *_args, **_kwargs):
            pytest.fail("raw_decode must not run before the item-count preflight")

    projector = _JsonArrayObjectProjector(lambda _entry: None, initial_item_count=1)
    projector._json = DecoderMustNotRun()
    with pytest.raises(
        MemoryReadError,
        match="interaction transcript exceeds the configured JSON item-count limit",
    ):
        projector.feed(b'[{"nested":{"items":[0,1]}}]')


def test_chunked_interaction_projector_integer_limit_is_independent_of_cpython_setting() -> None:
    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(0)
        oversized = b'{"value":' + b"9" * 4301 + b"}"
        with pytest.raises(
            MemoryReadError,
            match="interaction transcript payload contains invalid JSON or a scalar beyond parser bounds",
        ):
            _project_chunked_json_array(b"[" + oversized + b"]")
    finally:
        sys.set_int_max_str_digits(previous_limit)


def test_memory_reader_json_object_has_an_explicit_depth_boundary() -> None:
    maximum_array_depth = 63  # plus the root object: 64 nested containers total
    accepted = b'{"value":' + b"[" * maximum_array_depth + b"0" + b"]" * maximum_array_depth + b"}"
    rejected = b'{"value":' + b"[" * (maximum_array_depth + 1) + b"0" + b"]" * (maximum_array_depth + 1) + b"}"

    assert isinstance(MemoryReader._json_object(accepted, "bounded reader object"), dict)
    with pytest.raises(
        MemoryReadError,
        match="bounded reader object is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        MemoryReader._json_object(rejected, "bounded reader object")


def test_memory_reader_integer_limit_is_independent_of_cpython_setting() -> None:
    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(0)
        accepted = b'{"value":' + b"9" * 4300 + b"}"
        parsed = MemoryReader._json_object(accepted, "bounded reader object")
        assert parsed["value"].bit_length() > 0

        for digit_count in (4301, 5000):
            rejected = b'{"value":' + b"9" * digit_count + b"}"
            with pytest.raises(
                MemoryReadError,
                match="synthetic reader object is not valid UTF-8 JSON or exceeds parser bounds",
            ):
                MemoryReader._json_object(rejected, "synthetic reader object")
    finally:
        sys.set_int_max_str_digits(previous_limit)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b'{"value":NaN}', id="nan-constant"),
        pytest.param(b'{"value":Infinity}', id="positive-infinity-constant"),
        pytest.param(b'{"value":-Infinity}', id="negative-infinity-constant"),
        pytest.param(b'{"value":1e10000}', id="float-overflow"),
    ],
)
def test_memory_reader_json_object_rejects_non_finite_numbers(raw: bytes) -> None:
    with pytest.raises(
        MemoryReadError,
        match="synthetic reader object is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        MemoryReader._json_object(raw, "synthetic reader object")


def test_memory_reader_json_depth_scanner_ignores_brackets_inside_strings() -> None:
    raw = b'{"value":"' + b"[" * 100 + b'"}'
    assert MemoryReader._json_object(raw, "synthetic reader object") == {
        "value": "[" * 100
    }


def test_memory_reader_catalogue_schema_loader_normalizes_recursive_schema_walker(
    monkeypatch,
) -> None:
    import sfra_memory.reader as reader_module

    class PackagedResource:
        def read_bytes(self):
            return b'{"type":"object"}'

    class PackagedFiles:
        def joinpath(self, *_parts):
            return PackagedResource()

    def fail_check_schema(*_args, **_kwargs):
        raise RecursionError("synthetic catalogue schema recursion overflow")

    monkeypatch.setattr(reader_module, "files", lambda _package: PackagedFiles())
    monkeypatch.setattr(
        reader_module.Draft202012Validator,
        "check_schema",
        fail_check_schema,
    )
    reader_module._catalogue_v2_validator.cache_clear()
    try:
        with pytest.raises(
            MemoryReadError,
            match="packaged v2 catalogue schema is missing or invalid",
        ):
            reader_module._catalogue_v2_validator()
    finally:
        reader_module._catalogue_v2_validator.cache_clear()


def test_memory_reader_catalogue_schema_loader_rejects_duplicate_schema_keys(
    monkeypatch,
) -> None:
    import sfra_memory.reader as reader_module

    class PackagedResource:
        def read_bytes(self):
            return b'{"type":"object","type":"array"}'

    class PackagedFiles:
        def joinpath(self, *_parts):
            return PackagedResource()

    monkeypatch.setattr(reader_module, "files", lambda _package: PackagedFiles())
    reader_module._catalogue_v2_validator.cache_clear()
    try:
        with pytest.raises(
            MemoryReadError,
            match="packaged v2 catalogue schema is missing or invalid",
        ):
            reader_module._catalogue_v2_validator()
    finally:
        reader_module._catalogue_v2_validator.cache_clear()


def test_memory_reader_catalogue_validator_normalizes_recursive_validation(
    monkeypatch,
) -> None:
    import sfra_memory.reader as reader_module

    class RecursiveValidator:
        @staticmethod
        def validate(_catalogue):
            raise RecursionError("synthetic catalogue validation recursion overflow")

    monkeypatch.setattr(
        reader_module,
        "_catalogue_v2_validator",
        lambda: RecursiveValidator(),
    )
    with pytest.raises(
        MemoryReadError,
        match="v2 catalogue failed strict schema validation",
    ):
        reader_module._validate_catalogue_v2({})



def test_reader_restores_full_transcript_and_compact_context():
    port = ReaderPort(sample_record())
    reader = MemoryReader(port)
    restored = reader.restore_session("session-restored")
    assert restored["records"][0]["entries"][0]["content"].startswith("We decided")
    assert restored["records"][0]["decisions"][0]["content"] == "Use GitHub as the durable store."
    compact = reader.build_recent_context(limit=5, include_transcripts=False)
    assert compact["sessions"][0]["entries"] == []
    assert compact["open_questions"][0]["question"] == "How should old context packs be retained?"


def test_reader_rejects_missing_session():
    reader = MemoryReader(ReaderPort(sample_record()))
    with pytest.raises(MemoryReadError):
        reader.restore_session("not-found")



def _facet_reader_port():
    from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id

    files = {}
    taxonomy = {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "demo",
        "version": 1,
        "status": "active",
        "facets": [
            {
                "facet_id": "subject",
                "parent_id": None,
                "label": "Subject",
                "definition": "The subject of a knowledge record.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [
                    {"value_id": "subject.person", "label": "Person"},
                    {"value_id": "subject.place", "label": "Place"},
                ],
                "applies_to": ["document"],
                "cardinality": "many",
            },
            {
                "facet_id": "subject.person.detail",
                "parent_id": "subject",
                "label": "Person detail",
                "definition": "A child facet for person-related documents.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "person.detail.biography", "label": "Biography"}],
                "applies_to": ["document"],
                "cardinality": "many",
            },
        ],
    }
    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_digest = content_digest(taxonomy_raw)
    taxonomy_path = "memory/v1/taxonomy/demo-v1.json"
    files[taxonomy_path] = taxonomy_raw

    def add_object(value):
        raw = canonical_json_bytes(value)
        digest = content_digest(raw)
        files[f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"] = raw
        return digest

    def add_knowledge_record(
        label,
        content,
        facet_value,
        assignment_state="confirmed",
        facet_id="subject",
    ):
        record = {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "record_kind": "knowledge_note",
            "created_at": "2026-12-09T12:00:00Z",
            "source": None,
            "body": {"label": label, "content": content},
            "facet_assignments": [],
            "provenance": [],
            "supersedes": None,
        }
        record_id = logical_record_id(record, "record_id")
        record["record_id"] = record_id
        assignment = {
            "format": "sfra.facet-assignment.v1",
            "schema_version": 1,
            "assignment_id": "sha256:" + (
                "a" if facet_value.endswith("person")
                else "b" if facet_value.endswith("place")
                else "c"
            ) * 64,
            "target": {
                "target_type": "document",
                "target_id": record_id,
                "content_hash": None,
                "source_commit_sha": None,
            },
            "taxonomy": {
                "taxonomy_id": "demo",
                "version": 1,
                "taxonomy_sha256": taxonomy_digest,
            },
            "facet_id": facet_id,
            "value": facet_value,
            "state": assignment_state,
            "origin": "user" if assignment_state == "confirmed" else "model",
            "confidence": 1.0 if assignment_state == "confirmed" else 0.8,
            "created_at": "2026-12-09T12:00:00Z",
            "valid_from": None,
            "valid_until": None,
            "supersedes": None,
            "evidence": [{"evidence_type": "human_review" if assignment_state == "confirmed" else "rule", "reference": "reader-fixture"}],
            "review": (
                {
                    "reviewer": "owner",
                    "reviewed_at": "2026-12-09T12:00:00Z",
                    "outcome": "confirmed",
                }
                if assignment_state == "confirmed"
                else None
            ),
        }
        assignment_digest = add_object(assignment)
        record["facet_assignments"] = [assignment_digest]
        record_digest = add_object(record)
        return record_digest, assignment_digest

    person_record, person_assignment = add_knowledge_record(
        "Person notes", "Biographical material", "subject.person", "confirmed"
    )
    place_record, place_assignment = add_knowledge_record(
        "Place notes", "Geographical material", "subject.place", "proposed"
    )
    child_record, child_assignment = add_knowledge_record(
        "Person detail notes",
        "Biographical details",
        "person.detail.biography",
        "confirmed",
        facet_id="subject.person.detail",
    )
    head = "2" * 40
    files["memory/v1/catalogue/current.json"] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v1",
        "schema_version": 1,
        "generation": 4,
        "branch": "sfra-memory",
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "path": taxonomy_path,
            "sha256": taxonomy_digest,
            "status": "active",
        },
        "source_snapshots": [],
        "computation_artifacts": [],
        "knowledge_records": [person_record, place_record, child_record],
        "interaction_records": [],
        "facet_assignments": [person_assignment, place_assignment, child_assignment],
        "event_head": {
            "sequence": 4,
            "event_id": "facet-reader",
            "event_sha256": "sha256:" + "c" * 64,
        },
        "updated_at": "2026-12-09T12:00:00Z",
    })

    class Port:
        def __init__(self):
            self.files = files

        def branch_head(self, branch="sfra-memory"):
            assert branch == "sfra-memory"
            return head

        def read_file(self, commit_sha, path):
            assert commit_sha == head
            return self.files.get(path)

    return Port()


def test_reader_rejects_overlong_taxonomy_path_before_exact_read():
    from sfra_memory.github_gitdata import MAX_MEMORY_PATH_LENGTH

    class RecordingPort:
        def __init__(self):
            self.reads = 0

        def read_file(self, commit_sha, path):
            self.reads += 1
            return None

    port = RecordingPort()
    reader = MemoryReader(port)
    path = "memory/v1/taxonomy/" + ("xy/" * 300_000) + "xy"
    catalogue = {
        "taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "path": path,
            "sha256": None,
        }
    }

    with pytest.raises(MemoryReadError, match="taxonomy identity or path is invalid"):
        reader._load_current_taxonomy(HEAD, catalogue)

    assert len(path) > MAX_MEMORY_PATH_LENGTH
    assert port.reads == 0


def test_knowledge_facet_query_defaults_to_confirmed_and_pins_taxonomy():
    reader = MemoryReader(_facet_reader_port())
    result = reader.query_knowledge_records(
        [{"facet_id": "subject", "value": "subject.person"}],
    )
    assert result["taxonomy_id"] == "demo"
    assert result["taxonomy_version"] == 1
    assert result["total_matches"] == 1
    assert result["results"][0]["record"]["body"]["label"] == "Person notes"
    assert result["results"][0]["facet_assignments"][0]["state"] == "confirmed"


def test_knowledge_facet_query_can_include_proposed_only_by_explicit_opt_in():
    reader = MemoryReader(_facet_reader_port())
    default_result = reader.query_knowledge_records([
        {"facet_id": "subject", "value": "subject.place"}
    ])
    assert default_result["total_matches"] == 0

    proposed_result = reader.query_knowledge_records(
        [{"facet_id": "subject", "value": "subject.place"}],
        states=("proposed",),
    )
    assert proposed_result["total_matches"] == 1
    assert proposed_result["results"][0]["record"]["body"]["label"] == "Place notes"


def test_knowledge_facet_query_supports_descendant_facets():
    reader = MemoryReader(_facet_reader_port())
    direct = reader.query_knowledge_records([
        {"facet_id": "subject.person.detail", "value": "person.detail.biography"}
    ])
    assert direct["total_matches"] == 1

    parent_without_descendants = reader.query_knowledge_records([
        {"facet_id": "subject", "value": "person.detail.biography"}
    ])
    assert parent_without_descendants["total_matches"] == 0

    parent_with_descendants = reader.query_knowledge_records(
        [{"facet_id": "subject", "value": "person.detail.biography"}],
        include_descendants=True,
    )
    assert parent_with_descendants["total_matches"] == 1
    assert (
        parent_with_descendants["results"][0]["record"]["body"]["label"]
        == "Person detail notes"
    )

def test_list_facet_assignments_uses_one_budgeted_network_read_scope() -> None:
    port = _facet_reader_port()
    port.network_backed = True
    observed_reads = []
    observed_api_budgets = []
    observed_tree_budgets = []
    branch_budgets = []

    def branch_head_with_budget(branch="sfra-memory", *, request_budget):
        branch_budgets.append(request_budget)
        request_budget.consume()
        return port.branch_head(branch)

    def read_file_streaming_with_budget(
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget,
    ):
        observed_reads.append((commit_sha, path))
        observed_api_budgets.append(request_budget)
        observed_tree_budgets.append(tree_get_budget)
        request_budget.consume()
        tree_get_budget.consume()
        return port.read_file(commit_sha, path)

    port.branch_head_with_budget = branch_head_with_budget
    port.read_file_streaming_with_budget = read_file_streaming_with_budget

    assignments = MemoryReader(port).list_facet_assignments()

    assert len(assignments) == 3
    assert len(observed_reads) >= 5
    assert len(branch_budgets) == 1
    assert len({id(budget) for budget in observed_api_budgets}) == 1
    assert len({id(budget) for budget in observed_tree_budgets}) == 1
    assert branch_budgets[0] is observed_api_budgets[0]
    assert observed_tree_budgets[0].parent is observed_api_budgets[0]
    assert observed_tree_budgets[0].used == len(observed_reads)
    assert observed_api_budgets[0].used == 1 + (2 * len(observed_reads))


def test_knowledge_reader_fails_closed_on_assignment_target_mismatch():
    from sfra_memory.canonical import canonical_json_bytes, content_digest

    port = _facet_reader_port()
    catalogue = json.loads(port.files[CATALOGUE])
    record_digest = catalogue["knowledge_records"][0]
    record_path = f"memory/v1/objects/sha256/{record_digest.split(':', 1)[1]}.json"
    record = json.loads(port.files[record_path])

    assignment_digest = record["facet_assignments"][0]
    assignment_path = f"memory/v1/objects/sha256/{assignment_digest.split(':', 1)[1]}.json"
    assignment = json.loads(port.files[assignment_path])
    assignment["target"]["target_id"] = "another-record"
    assignment_bytes = canonical_json_bytes(assignment)
    replacement_assignment_digest = content_digest(assignment_bytes)
    replacement_assignment_path = (
        f"memory/v1/objects/sha256/{replacement_assignment_digest.split(':', 1)[1]}.json"
    )
    del port.files[assignment_path]
    port.files[replacement_assignment_path] = assignment_bytes

    record["facet_assignments"] = [replacement_assignment_digest]
    record_bytes = canonical_json_bytes(record)
    replacement_record_digest = content_digest(record_bytes)
    replacement_record_path = (
        f"memory/v1/objects/sha256/{replacement_record_digest.split(':', 1)[1]}.json"
    )
    del port.files[record_path]
    port.files[replacement_record_path] = record_bytes

    catalogue["knowledge_records"][0] = replacement_record_digest
    catalogue["facet_assignments"][0] = replacement_assignment_digest
    port.files[CATALOGUE] = canonical_json_bytes(catalogue)

    with pytest.raises(MemoryReadError, match="target does not match"):
        MemoryReader(port).list_knowledge_records()



@pytest.mark.parametrize("invalid_commit_sha", ["", False, 0, []])
def test_reader_does_not_fall_back_for_explicit_falsey_invalid_commit_sha(
    invalid_commit_sha,
) -> None:
    port = ReaderPort(sample_record())
    branch_head_calls = []
    read_calls = []
    original_read_file = port.read_file

    def tracked_branch_head(branch=BRANCH):
        branch_head_calls.append(branch)
        return HEAD

    def tracked_read_file(commit_sha, path):
        read_calls.append((commit_sha, path))
        return original_read_file(commit_sha, path)

    port.branch_head = tracked_branch_head
    port.read_file = tracked_read_file

    with pytest.raises(MemoryReadError, match="memory commit identity is invalid"):
        MemoryReader(port).list_interactions(commit_sha=invalid_commit_sha)

    assert branch_head_calls == []
    assert read_calls == []


def test_reader_honors_explicit_falsey_commit_sha_string_subclass() -> None:
    class FalseyCommitSha(str):
        def __bool__(self) -> bool:
            return False

        def __str__(self) -> str:
            raise AssertionError("caller-controlled __str__ must not run")

    port = ReaderPort(sample_record())
    branch_head_calls = []
    read_calls = []
    original_read_file = port.read_file

    def forbidden_branch_head(branch=BRANCH):
        branch_head_calls.append(branch)
        raise AssertionError("explicit commit SHA must not read the moving branch head")

    def tracked_read_file(commit_sha, path):
        read_calls.append((commit_sha, path))
        return original_read_file(commit_sha, path)

    port.branch_head = forbidden_branch_head
    port.read_file = tracked_read_file

    result = MemoryReader(port).list_interactions(commit_sha=FalseyCommitSha(HEAD))

    assert len(result) == 1
    assert all(commit_sha == HEAD for commit_sha, _path in read_calls)
    assert branch_head_calls == []




def test_reader_rejects_oversized_explicit_commit_sha_before_copy(tmp_path) -> None:
    import tracemalloc

    class OversizedCommitSha(str):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

    # The caller-owned value is allocated before tracing; only validation-time
    # allocations are measured.
    invalid_sha = OversizedCommitSha("a" * 4_000_000)
    port = ReaderPort(sample_record())
    branch_head_calls = []
    read_calls = []

    def forbidden_branch_head(branch=BRANCH):
        branch_head_calls.append(branch)
        raise AssertionError("an explicit SHA must not consult the moving branch head")

    def forbidden_read_file(commit_sha, path):
        read_calls.append((commit_sha, path))
        raise AssertionError("an invalid explicit SHA must be rejected before adapter reads")

    port.branch_head = forbidden_branch_head
    port.read_file = forbidden_read_file

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(MemoryReadError, match="memory commit identity is invalid"):
            MemoryReader(port).list_interactions(commit_sha=invalid_sha)
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()

    assert branch_head_calls == []
    assert read_calls == []


def test_assignment_targets_entity_record_require_matching_type_and_stable_id() -> None:
    entity_id = "ent:synthetic"
    record = {
        "record_kind": "entity",
        "record_id": "sha256:" + "1" * 64,
        "body": {"entity": {"entity_id": entity_id}},
    }

    assert MemoryReader._assignment_targets_record(
        {"target": {"target_type": "entity", "target_id": entity_id}},
        record,
    )
    assert not MemoryReader._assignment_targets_record(
        {"target": {"target_type": "relation", "target_id": entity_id}},
        record,
    )
    assert not MemoryReader._assignment_targets_record(
        {"target": {"target_type": "entity", "target_id": record["record_id"]}},
        record,
    )


def test_assignment_targets_relation_record_require_matching_type_and_stable_id() -> None:
    relation_id = "rel:synthetic"
    record = {
        "record_kind": "relation",
        "record_id": "sha256:" + "2" * 64,
        "body": {"relation": {"relation_id": relation_id}},
    }

    assert MemoryReader._assignment_targets_record(
        {"target": {"target_type": "relation", "target_id": relation_id}},
        record,
    )
    assert not MemoryReader._assignment_targets_record(
        {"target": {"target_type": "entity", "target_id": relation_id}},
        record,
    )
    assert not MemoryReader._assignment_targets_record(
        {"target": {"target_type": "relation", "target_id": record["record_id"]}},
        record,
    )


def test_generic_knowledge_record_cannot_match_typed_registry_targets() -> None:
    entity_id = "ent:embedded-but-not-typed"
    relation_id = "rel:embedded-but-not-typed"
    record = {
        "record_kind": "knowledge_note",
        "record_id": "sha256:" + "3" * 64,
        "body": {
            "entity": {"entity_id": entity_id},
            "relation": {"relation_id": relation_id},
        },
    }

    assert not MemoryReader._assignment_targets_record(
        {"target": {"target_type": "entity", "target_id": entity_id}},
        record,
    )
    assert not MemoryReader._assignment_targets_record(
        {"target": {"target_type": "relation", "target_id": relation_id}},
        record,
    )
    assert not MemoryReader._assignment_targets_record(
        {"target": {"target_type": "entity", "target_id": record["record_id"]}},
        record,
    )



def test_reader_rejects_hostile_bytes_subclasses_before_any_byte_hooks() -> None:
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("caller-defined bytes truthiness must not run")

        def __len__(self):
            raise AssertionError("caller-defined bytes length must not run")

        def decode(self, *_args, **_kwargs):
            raise AssertionError("caller-defined bytes decode must not run")

    hostile = HostileBytes(b'{"value":1}')

    with pytest.raises(
        MemoryReadError,
        match="synthetic reader object is not exact built-in bytes",
    ):
        MemoryReader._json_object(hostile, "synthetic reader object")

    port = ReaderPort(sample_record())

    def hostile_read_file(commit_sha, path):
        assert commit_sha == HEAD
        assert path == CATALOGUE
        return hostile

    port.read_file = hostile_read_file
    with pytest.raises(
        MemoryReadError,
        match="exact-commit memory reader returned non-exact bytes",
    ):
        MemoryReader(port)._read_exact_file(HEAD, CATALOGUE)


def _reader_chunked_manifest(entries_raw):
    digest = content_digest(entries_raw)
    path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
    manifest = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type="application/vnd.sfra.interaction-entries+json",
        sha256=digest,
        byte_size=len(entries_raw),
        parts=[
            PayloadChunkManifestPart(
                path=path,
                sha256=digest,
                byte_size=len(entries_raw),
                path_scheme=SHA256_PREFIX_2_V1,
            )
        ],
        expected_media_type="application/vnd.sfra.interaction-entries+json",
    )
    return path, manifest


def _reader_port_with_chunked_interaction_entry(entry):
    record = sample_record()
    record["entries"] = []
    entries_raw = canonical_json_bytes([entry])
    path, manifest = _reader_chunked_manifest(entries_raw)
    record["transcript_payload"] = manifest
    record["interaction_id"] = logical_record_id(record, "interaction_id")
    port = ReaderPort(record)
    port.files[path] = entries_raw
    return port


def test_network_reader_shares_one_get_budget_across_object_schema_and_payload_reads(monkeypatch):
    entry = {
        "entry_id": "bounded-read",
        "entry_type": "message",
        "created_at": "2026-12-09T12:00:00Z",
        "content": "all reads share one invocation budget",
    }
    port = _reader_port_with_chunked_interaction_entry(entry)
    port.network_backed = True
    observed_reads = []
    observed_budgets = []
    branch_budgets = []

    def branch_head_with_budget(branch=BRANCH, *, request_budget):
        branch_budgets.append(request_budget)
        request_budget.consume()
        return port.branch_head(branch)

    def read_file_streaming_with_budget(
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget,
    ):
        observed_reads.append((commit_sha, path))
        observed_budgets.append((tree_get_budget, request_budget))
        request_budget.consume()
        tree_get_budget.consume()
        return port.read_file(commit_sha, path)

    port.branch_head_with_budget = branch_head_with_budget
    port.read_file_streaming_with_budget = read_file_streaming_with_budget
    monkeypatch.setattr(reader_module, "MAX_CATALOGUE_PAGE_API_GETS", 64)

    catalogue = json.loads(port.files[CATALOGUE])
    interaction_sha = catalogue["interaction_records"][0]
    interaction_path = f"memory/v1/objects/sha256/{interaction_sha.split(':', 1)[1]}.json"
    chunk_path = next(path for path in port.files if "/chunks/" in path)

    result = MemoryReader(port).load_interaction_transcript(interaction_sha)

    assert result == [entry]
    assert {path for _commit, path in observed_reads} == {
        CATALOGUE,
        interaction_path,
        "memory/v1/schemas/interaction-record.schema.json",
        chunk_path,
    }
    assert len({id(tree) for tree, _api in observed_budgets}) == 1
    assert len({id(api) for _tree, api in observed_budgets}) == 1
    assert len(branch_budgets) == 1
    assert branch_budgets[0] is observed_budgets[0][1]
    tree_budget, api_budget = observed_budgets[0]
    assert tree_budget.parent is api_budget
    assert tree_budget.used == len(observed_reads)
    assert api_budget.used == 1 + (2 * len(observed_reads))


def test_network_reader_hydration_fails_closed_without_budgeted_reader_before_io():
    port = ReaderPort(sample_record())
    port.network_backed = True
    branch_calls = []

    def branch_head(branch=BRANCH):
        branch_calls.append(branch)
        return HEAD

    def read_file(commit_sha, path):
        raise AssertionError("unbudgeted network-backed exact reads must not run")

    port.branch_head = branch_head
    port.read_file = read_file

    with pytest.raises(
        MemoryReadError,
        match="network-backed MemoryReader operations require read_file_streaming_with_budget",
    ):
        MemoryReader(port).load_interaction_transcript("sha256:" + "a" * 64)

    assert branch_calls == []


def test_network_reader_hydration_stops_at_one_shared_api_budget(monkeypatch):
    entry = {
        "entry_id": "budget-exhaustion",
        "entry_type": "message",
        "created_at": "2026-12-09T12:00:00Z",
        "content": "budget must be shared",
    }
    port = _reader_port_with_chunked_interaction_entry(entry)
    port.network_backed = True
    observed_reads = []
    observed_api_budgets = []

    def branch_head_with_budget(branch=BRANCH, *, request_budget):
        observed_api_budgets.append(request_budget)
        request_budget.consume()
        return port.branch_head(branch)

    def read_file_streaming_with_budget(
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget,
    ):
        observed_reads.append(path)
        observed_api_budgets.append(request_budget)
        request_budget.consume()
        tree_get_budget.consume()
        return port.read_file(commit_sha, path)

    port.branch_head_with_budget = branch_head_with_budget
    port.read_file_streaming_with_budget = read_file_streaming_with_budget
    monkeypatch.setattr(reader_module, "MAX_CATALOGUE_PAGE_API_GETS", 4)

    catalogue = json.loads(port.files[CATALOGUE])
    interaction_sha = catalogue["interaction_records"][0]

    with pytest.raises(
        MemoryReadError,
        match="shared GitHub GET/Tree GET budget",
    ):
        MemoryReader(port).load_interaction_transcript(interaction_sha)

    assert observed_reads[0] == CATALOGUE
    assert len(observed_reads) == 2
    assert len({id(budget) for budget in observed_api_budgets}) == 1
    assert observed_api_budgets[0].used == 4


def test_network_reader_binds_payload_index_root_and_lazy_reads_to_operation_budget(monkeypatch):
    port = ReaderPort(sample_record())
    port.network_backed = True
    reads = []
    opened = []
    api_budgets = []
    tree_budgets = []
    root_bytes = canonical_json_bytes({"event_count": 1})
    root_sha = content_digest(root_bytes)
    event_head = {
        "event_count": 1,
        "event_id_key": "sha256:" + "2" * 64,
        "event_sha256": "sha256:" + "3" * 64,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": None,
        "root_path": event_ledger_root_path(root_sha),
        "root_sha256": root_sha,
        "schema_version": 2,
        "sequence": 1,
    }
    port.files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(event_head)
    port.files[event_head["root_path"]] = root_bytes

    def read_file_streaming_with_budget(
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget,
    ):
        reads.append(path)
        api_budgets.append(request_budget)
        tree_budgets.append(tree_get_budget)
        request_budget.consume()
        tree_get_budget.consume()
        return port.read_file(commit_sha, path)

    def open_root(
        observed_port,
        commit_sha,
        observed_root_bytes,
        *,
        tree_get_budget=None,
        request_budget=None,
        budgeted_reader=None,
    ):
        opened.append((observed_port, commit_sha, observed_root_bytes, tree_get_budget, request_budget, budgeted_reader))
        return object()

    port.read_file_streaming_with_budget = read_file_streaming_with_budget
    monkeypatch.setattr(
        reader_module.EventLedgerPayloadChunkIndex,
        "from_root_descriptor",
        staticmethod(open_root),
    )

    reader = MemoryReader(port)
    reader._snapshot_meta[HEAD] = ("sfra.memory.catalogue.v2", 1)
    with reader_module._memory_reader_read_scope(reader) as context:
        result = reader._load_payload_chunk_index(HEAD)

    assert result is reader._payload_index_cache[(HEAD, event_head["root_sha256"])]
    assert reads == [EVENT_LEDGER_HEAD_PATH, event_head["root_path"]]
    assert len({id(budget) for budget in api_budgets}) == 1
    assert len({id(budget) for budget in tree_budgets}) == 1
    assert api_budgets[0] is context.request_budget
    assert tree_budgets[0] is context.tree_get_budget
    assert opened == [(
        port,
        HEAD,
        root_bytes,
        context.tree_get_budget,
        context.request_budget,
        read_file_streaming_with_budget,
    )]


def test_cached_payload_index_rebinds_to_each_public_read_budget(monkeypatch):
    port = ReaderPort(sample_record())
    port.network_backed = True
    root_bytes = canonical_json_bytes({"event_count": 1})
    root_sha = content_digest(root_bytes)
    event_head = {
        "event_count": 1,
        "event_id_key": "sha256:" + "2" * 64,
        "event_sha256": "sha256:" + "3" * 64,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": None,
        "root_path": event_ledger_root_path(root_sha),
        "root_sha256": root_sha,
        "schema_version": 2,
        "sequence": 1,
    }
    port.files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(event_head)
    port.files[event_head["root_path"]] = root_bytes

    def read_file_streaming_with_budget(
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget,
    ):
        request_budget.consume()
        tree_get_budget.consume()
        return port.read_file(commit_sha, path)

    class CachedIndex:
        def __init__(self):
            self.bindings = []

        def bind_tree_get_budget(
            self,
            tree_get_budget,
            *,
            request_budget=None,
            budgeted_reader=None,
        ):
            self.bindings.append((tree_get_budget, request_budget, budgeted_reader))

    cached_index = CachedIndex()

    def open_root(*_args, **_kwargs):
        return cached_index

    port.read_file_streaming_with_budget = read_file_streaming_with_budget
    monkeypatch.setattr(
        reader_module.EventLedgerPayloadChunkIndex,
        "from_root_descriptor",
        staticmethod(open_root),
    )

    reader = MemoryReader(port)
    reader._snapshot_meta[HEAD] = ("sfra.memory.catalogue.v2", 1)
    with reader_module._memory_reader_read_scope(reader) as first_context:
        assert reader._load_payload_chunk_index(HEAD) is cached_index

    with reader_module._memory_reader_read_scope(reader) as second_context:
        assert reader._load_payload_chunk_index(HEAD) is cached_index

    assert first_context.request_budget is not second_context.request_budget
    assert first_context.tree_get_budget is not second_context.tree_get_budget
    assert len(cached_index.bindings) == 1
    assert cached_index.bindings[0] == (
        second_context.tree_get_budget,
        second_context.request_budget,
        read_file_streaming_with_budget,
    )


def test_reader_rejects_inline_interaction_entry_outside_exact_commit_schema():
    record = sample_record()
    record["entries"][0]["unexpected"] = "not in the persisted entry schema"
    record["interaction_id"] = logical_record_id(record, "interaction_id")
    reader = MemoryReader(ReaderPort(record))

    with pytest.raises(
        MemoryReadError,
        match="interaction transcript entry failed its exact-commit schema",
    ):
        reader.restore_session("session-restored")


def test_reader_rejects_chunked_interaction_entry_outside_exact_commit_schema():
    entry = {
        "entry_id": "invalid-attachment",
        "entry_type": "attachment_ref",
        "created_at": "2026-12-09T12:00:00Z",
        "content": "attached file",
        "attachments": [{
            "media_type": "application/pdf",
            "reference": "attachments/file.pdf",
            "unexpected": True,
        }],
    }
    reader = MemoryReader(_reader_port_with_chunked_interaction_entry(entry))

    with pytest.raises(
        MemoryReadError,
        match="interaction transcript entry failed its exact-commit schema",
    ):
        reader.restore_session("session-restored")


def test_reader_decision_projection_validates_every_chunked_entry():
    valid_decision = {
        "entry_id": "decision",
        "entry_type": "decision",
        "created_at": "2026-12-09T12:00:00Z",
        "content": "valid",
    }
    invalid_message = {
        "entry_id": "message",
        "entry_type": "message",
        "created_at": "2026-12-09T12:00:00Z",
        "content": "invalid",
        "unrecognized": "must fail even when projecting decisions",
    }
    # The first chunk contains a decision, but the full stream must still be
    # validated before a partial decision projection is returned.
    entries_raw = canonical_json_bytes([valid_decision, invalid_message])
    record = sample_record()
    record["entries"] = []
    path, manifest = _reader_chunked_manifest(entries_raw)
    record["transcript_payload"] = manifest
    record["interaction_id"] = logical_record_id(record, "interaction_id")
    port = ReaderPort(record)
    port.files[path] = entries_raw

    reader = MemoryReader(port)
    with pytest.raises(
        MemoryReadError,
        match="interaction transcript entry failed its exact-commit schema",
    ):
        reader.build_recent_context(limit=5, include_transcripts=False)


def test_reader_requires_exact_commit_interaction_item_schema():
    port = ReaderPort(sample_record())
    port.files["memory/v1/schemas/interaction-record.schema.json"] = canonical_json_bytes({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"entries": {"type": "array"}},
    })
    reader = MemoryReader(port)

    with pytest.raises(
        MemoryReadError,
        match="interaction record schema has no valid exact entries.items contract",
    ):
        reader.restore_session("session-restored")

@pytest.mark.parametrize("commit_sha", [None, HEAD])
def test_catalogue_page_charges_snapshot_reads_to_shared_get_budget(
    monkeypatch,
    commit_sha,
) -> None:
    class BudgetedReaderPort(ReaderPort):
        def __init__(self, record):
            super().__init__(record)
            self.branch_budget_calls = []
            self.budgeted_reads = []
            self.request_budget = None

        def branch_head_with_budget(self, branch=BRANCH, *, request_budget):
            self.branch_budget_calls.append(branch)
            self.request_budget = request_budget
            request_budget.consume()
            return self.branch_head(branch)

        def read_file_streaming_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget,
        ):
            self.budgeted_reads.append((commit_sha, path))
            self.request_budget = request_budget
            # One GET resolves the exact commit tree; the Tree GET itself also
            # charges the linked API budget through its parent.
            request_budget.consume()
            tree_get_budget.consume()
            return self.read_file(commit_sha, path)

    monkeypatch.setattr(reader_module, "MAX_CATALOGUE_PAGE_API_GETS", 1)
    port = BudgetedReaderPort(sample_record())

    with pytest.raises(MemoryReadError, match="snapshot or bounded GET budget"):
        MemoryReader(port).read_catalogue_page(
            "interaction_records",
            limit=10,
            commit_sha=commit_sha,
        )

    assert port.branch_budget_calls == ([] if commit_sha is not None else [BRANCH])
    assert port.budgeted_reads == [(HEAD, CATALOGUE)]
    assert port.request_budget is not None
    assert port.request_budget.used == 1


def test_reader_github_branch_head_fallback_uses_budgeted_base_method() -> None:
    source = ReaderPort(sample_record())
    port = GitHubGitDataPort("yeatu/obsidianGP", "synthetic-test-token")
    branch_head_override_calls = []
    request_calls = []
    budgeted_reads = []

    def forbidden_instance_branch_head(*_args, **_kwargs):
        branch_head_override_calls.append(True)
        raise AssertionError("caller-controlled branch_head override must not run")

    def budgeted_request(
        method,
        route,
        payload=None,
        *,
        tree_get_budget=None,
        request_budget=None,
    ):
        request_calls.append((method, route))
        assert method == "GET"
        assert route == "/repos/yeatu/obsidianGP/git/ref/heads/sfra-memory"
        assert request_budget is not None
        request_budget.consume()
        return {"object": {"sha": HEAD}}

    def budgeted_read(
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget,
    ):
        budgeted_reads.append((commit_sha, path))
        assert commit_sha == HEAD
        tree_get_budget.consume()
        return source.read_file(commit_sha, path)

    # Model a third-party instance override that could otherwise return an
    # unchecked branch SHA without charging the invocation-wide API budget.
    port.branch_head = forbidden_instance_branch_head
    port._request = budgeted_request
    port.read_file_streaming_with_budget = budgeted_read

    api_budget = GitHubGetRequestBudget(
        limit=10,
        purpose="synthetic Reader branch-head and Catalogue API budget",
    )
    tree_budget = GitTreeRequestBudget(
        limit=10,
        purpose="synthetic Reader Catalogue Tree budget",
        parent=api_budget,
    )
    head, catalogue = MemoryReader(port)._snapshot(
        None,
        allow_v2=True,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
        budgeted_reader=budgeted_read,
        branch_head_with_budget=None,
        network_backed=True,
    )

    assert head == HEAD
    assert catalogue["format"] == "sfra.memory.catalogue.v1"
    assert branch_head_override_calls == []
    assert request_calls == [
        ("GET", "/repos/yeatu/obsidianGP/git/ref/heads/sfra-memory")
    ]
    assert budgeted_reads == [(HEAD, CATALOGUE)]
    assert api_budget.used == 2
    assert tree_budget.used == 1


def test_catalogue_page_normalizes_hostile_family_and_cursor_before_string_operations() -> None:
    class HostileText(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled __eq__ must not run")

        def __bool__(self):
            raise AssertionError("caller-controlled __bool__ must not run")

    port = ReaderPort(sample_record())
    read_calls = []
    original_read = port.read_file

    def track_read(commit_sha, path):
        read_calls.append((commit_sha, path))
        return original_read(commit_sha, path)

    port.read_file = track_read
    reader = MemoryReader(port)

    page = reader.read_catalogue_page(
        HostileText("knowledge_records"),
        limit=10,
        commit_sha=HEAD,
    )
    assert page["family"] == "knowledge_records"
    assert page["items"] == []

    with pytest.raises(MemoryReadError, match="catalogue cursor is invalid"):
        reader.read_catalogue_page(
            "knowledge_records",
            limit=10,
            cursor=HostileText("not-a-valid-cursor"),
            commit_sha=HEAD,
        )
    assert read_calls
    assert all(type(commit_sha) is str for commit_sha, _path in read_calls)


@pytest.mark.parametrize("field", ["family", "cursor"])
def test_catalogue_page_rejects_oversized_text_before_adapter_access(field: str) -> None:
    class OversizedText(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled __eq__ must not run")

        def __bool__(self):
            raise AssertionError("caller-controlled __bool__ must not run")

    port = ReaderPort(sample_record())
    branch_head_calls = []
    read_calls = []

    def forbidden_branch_head(branch=BRANCH):
        branch_head_calls.append(branch)
        raise AssertionError("invalid page text must be rejected before branch-head lookup")

    def forbidden_read_file(commit_sha, path):
        read_calls.append((commit_sha, path))
        raise AssertionError("invalid page text must be rejected before adapter reads")

    port.branch_head = forbidden_branch_head
    port.read_file = forbidden_read_file
    kwargs = {"family": "knowledge_records", "limit": 10}
    if field == "family":
        kwargs["family"] = OversizedText("x" * 65)
    else:
        kwargs["cursor"] = OversizedText("x" * 513)

    with pytest.raises(MemoryReadError, match="catalogue page family or cursor is invalid"):
        MemoryReader(port).read_catalogue_page(**kwargs)

    assert branch_head_calls == []
    assert read_calls == []


def test_reader_rejects_hostile_non_string_class_without_adapter_access() -> None:
    class HostileScalar:
        def __getattribute__(self, name):
            if name == "__class__":
                raise AssertionError("Reader validation must not inspect caller __class__")
            return object.__getattribute__(self, name)

    port = ReaderPort(sample_record())
    branch_head_calls = []
    read_calls = []
    original_read = port.read_file

    def tracked_branch_head(branch=BRANCH):
        branch_head_calls.append(branch)
        return HEAD

    def tracked_read_file(commit_sha, path):
        read_calls.append((commit_sha, path))
        return original_read(commit_sha, path)

    port.branch_head = tracked_branch_head
    port.read_file = tracked_read_file
    reader = MemoryReader(port)

    with pytest.raises(MemoryReadError, match="memory commit identity is invalid"):
        reader.list_interactions(commit_sha=HostileScalar())

    with pytest.raises(MemoryReadError, match="catalogue page family or cursor is invalid"):
        reader.read_catalogue_page(HostileScalar(), limit=5)

    with pytest.raises(MemoryReadError, match="catalogue page family or cursor is invalid"):
        reader.read_catalogue_page("knowledge_records", limit=5, cursor=HostileScalar())

    assert branch_head_calls == []
    assert read_calls == []


def test_reader_exact_file_forwards_captured_network_classification_and_budgets() -> None:
    port = ReaderPort(sample_record())
    reader = MemoryReader(port)
    api_budget = GitHubGetRequestBudget(limit=10, purpose="test exact-read API budget")
    tree_budget = GitTreeRequestBudget(
        limit=10,
        purpose="test exact-read Tree budget",
        parent=api_budget,
    )
    observed = []

    def budgeted_reader(
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget,
    ):
        observed.append((commit_sha, path, tree_get_budget, request_budget))
        tree_get_budget.consume()
        return port.read_file(commit_sha, path)

    raw = reader._read_exact_file(
        HEAD,
        CATALOGUE,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
        budgeted_reader=budgeted_reader,
        network_backed=True,
    )

    assert type(raw) is bytes
    assert observed == [(HEAD, CATALOGUE, tree_budget, api_budget)]
    assert api_budget.used == 1
    assert tree_budget.used == 1


def test_reader_exact_file_rejects_network_snapshot_without_linked_budgets_before_io() -> None:
    port = ReaderPort(sample_record())
    reads = []
    original_read = port.read_file

    def tracked_read(commit_sha, path):
        reads.append((commit_sha, path))
        return original_read(commit_sha, path)

    port.read_file = tracked_read

    with pytest.raises(
        MemoryReadError,
        match="network-backed exact reads require linked API/Tree GET budgets",
    ):
        MemoryReader(port)._read_exact_file(
            HEAD,
            CATALOGUE,
            network_backed=True,
        )

    assert reads == []


def test_network_backed_catalogue_page_reader_rejects_missing_budget_capability_before_reads() -> None:
    class NetworkReaderPort(ReaderPort):
        network_backed = True

        def __init__(self, record):
            super().__init__(record)
            self.branch_head_calls = []
            self.read_calls = []

        def branch_head(self, branch=BRANCH):
            self.branch_head_calls.append(branch)
            return super().branch_head(branch)

        def read_file(self, commit_sha, path):
            self.read_calls.append((commit_sha, path))
            return super().read_file(commit_sha, path)

    port = NetworkReaderPort(sample_record())

    with pytest.raises(
        MemoryReadError,
        match="network-backed MemoryReader operations require read_file_streaming_with_budget",
    ):
        MemoryReader(port).read_catalogue_page(
            "interaction_records",
            limit=10,
        )

    assert port.branch_head_calls == []
    assert port.read_calls == []


def test_catalogue_page_reuses_captured_budgeted_read_capability() -> None:
    class OneShotCapabilityPort(ReaderPort):
        def __init__(self):
            super().__init__(sample_record())
            self.read_capability_lookups = 0
            self.budgeted_reads = []
            self.api_budget = None

        @property
        def read_file_streaming_with_budget(self):
            self.read_capability_lookups += 1
            if self.read_capability_lookups > 1:
                raise AssertionError("Reader must not re-read a caller-controlled capability")
            return self._read_with_budget

        def branch_head_with_budget(self, branch=BRANCH, *, request_budget):
            self.api_budget = request_budget
            request_budget.consume()
            return self.branch_head(branch)

        def _read_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget,
        ):
            self.budgeted_reads.append((commit_sha, path))
            self.api_budget = request_budget
            tree_get_budget.consume()
            return self.read_file(commit_sha, path)

    port = OneShotCapabilityPort()
    page = MemoryReader(port).read_catalogue_page(
        "interaction_records",
        limit=10,
    )

    assert page["memory_commit_sha"] == HEAD
    assert port.read_capability_lookups == 1
    assert port.budgeted_reads == [(HEAD, CATALOGUE)]
    assert port.api_budget is not None
    assert port.api_budget.used == 2

def test_persistent_catalogue_reader_reuses_captured_budgeted_node_capability() -> None:
    digest = "sha256:" + ("a" * 64)
    ordered, _membership, root_bytes = build_catalogue_indexes(
        [digest],
        leaf_capacity=2,
        fanout=3,
    )
    nodes = {
        catalogue_index_node_path(node_digest): raw
        for node_digest, raw in ordered.nodes.items()
    }

    class OneShotCapabilityPort:
        def __init__(self):
            self.capability_lookups = 0
            self.network_marker_lookups = 0
            self.reads = []

        @property
        def network_backed(self):
            self.network_marker_lookups += 1
            if self.network_marker_lookups > 1:
                raise AssertionError("B+ reader must not re-read a caller-controlled network marker")
            return True

        @property
        def read_file_streaming_with_budget(self):
            self.capability_lookups += 1
            if self.capability_lookups > 1:
                raise AssertionError("B+ reader must not re-read a caller-controlled capability")
            return self._read_with_budget

        def _read_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert commit_sha == HEAD
            self.reads.append(path)
            tree_get_budget.consume()
            return nodes.get(path)

        def read_file(self, commit_sha, path):
            raise AssertionError("budgeted B+ reads must not fall back to unbudgeted reads")

    from sfra_memory.github_gitdata import capture_gitdata_capabilities

    port = OneShotCapabilityPort()
    # Reader captures these adapter capabilities once and passes the exact
    # same snapshots into the lazy B+ reader. The constructor must not perform
    # a second caller-controlled attribute lookup.
    (
        captured_network_backed,
        captured_reader,
        captured_branch_head_reader,
    ) = capture_gitdata_capabilities(port)
    assert captured_branch_head_reader is None
    api_budget = GitHubGetRequestBudget(limit=10, purpose="test Catalogue API budget")
    tree_budget = GitTreeRequestBudget(
        limit=10,
        purpose="test Catalogue Tree budget",
        parent=api_budget,
    )
    reader = PersistentCatalogueIndexReader(
        port,
        HEAD,
        root_bytes,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
        budgeted_reader=captured_reader,
        network_backed=captured_network_backed,
    )

    assert reader.page(0, 1) == [(0, digest)]
    assert port.capability_lookups == 1
    assert port.network_marker_lookups == 1
    assert len(port.reads) == 1
    assert api_budget.used == 1
    assert tree_budget.used == 1

@pytest.mark.parametrize(
    ("network_marker", "alternate_marker"),
    [
        (1, None),
        ("true", False),
        (False, 1),
    ],
)
def test_catalogue_page_rejects_malformed_network_markers_before_io(
    network_marker,
    alternate_marker,
) -> None:
    class InvalidMarkerPort(ReaderPort):
        network_backed = network_marker
        is_network_backed = alternate_marker

        def __init__(self, record):
            super().__init__(record)
            self.branch_head_calls = 0
            self.read_calls = 0

        def branch_head(self, branch=BRANCH):
            self.branch_head_calls += 1
            return super().branch_head(branch)

        def read_file(self, commit_sha, path):
            self.read_calls += 1
            return super().read_file(commit_sha, path)

    port = InvalidMarkerPort(sample_record())
    with pytest.raises(
        MemoryReadError,
        match="Catalogue page adapter network marker is invalid",
    ):
        MemoryReader(port).read_catalogue_page("knowledge_records", limit=10)

    assert port.branch_head_calls == 0
    assert port.read_calls == 0

def test_catalogue_page_normalizes_network_marker_descriptor_failure_before_io() -> None:
    class HostileMarkerPort(ReaderPort):
        @property
        def network_backed(self):
            raise RuntimeError("CALLER_CONTROLLED_MARKER_DETAIL")

        def __init__(self, record):
            super().__init__(record)
            self.branch_head_calls = 0
            self.read_calls = 0

        def branch_head(self, branch=BRANCH):
            self.branch_head_calls += 1
            return super().branch_head(branch)

        def read_file(self, commit_sha, path):
            self.read_calls += 1
            return super().read_file(commit_sha, path)

    port = HostileMarkerPort(sample_record())
    with pytest.raises(
        MemoryReadError,
        match="Catalogue page adapter network marker is invalid",
    ) as caught:
        MemoryReader(port).read_catalogue_page("knowledge_records", limit=10)

    assert "CALLER_CONTROLLED_MARKER_DETAIL" not in str(caught.value)
    assert port.branch_head_calls == 0
    assert port.read_calls == 0

def test_reader_rejects_duplicate_keys_in_memory_catalogue() -> None:
    port = ReaderPort(sample_record())
    raw = port.files[CATALOGUE]
    assert b'"generation":1' in raw
    port.files[CATALOGUE] = raw.replace(
        b'"generation":1',
        b'"generation":2,"generation":1',
        1,
    )

    with pytest.raises(
        MemoryReadError,
        match="memory catalogue is not valid UTF-8 JSON",
    ):
        MemoryReader(port).list_interactions()

def test_reader_rejects_duplicate_keys_in_content_addressed_record() -> None:
    port = ReaderPort(sample_record())
    catalogue = json.loads(port.files[CATALOGUE])
    old_digest = catalogue["interaction_records"][0]
    old_path = (
        "memory/v1/objects/sha256/"
        f"{old_digest.split(':', 1)[1]}.json"
    )
    raw = port.files[old_path]
    assert b'"sequence":1' in raw
    ambiguous = raw.replace(
        b'"sequence":1',
        b'"sequence":2,"sequence":1',
        1,
    )
    new_digest = content_digest(ambiguous)
    new_path = (
        "memory/v1/objects/sha256/"
        f"{new_digest.split(':', 1)[1]}.json"
    )
    del port.files[old_path]
    port.files[new_path] = ambiguous
    catalogue["interaction_records"] = [new_digest]
    port.files[CATALOGUE] = canonical_json_bytes(catalogue)

    with pytest.raises(
        MemoryReadError,
        match="memory object is not valid UTF-8 JSON",
    ):
        MemoryReader(port).list_interactions()

def test_reader_rejects_noncanonical_whitespace_in_memory_catalogue() -> None:
    port = ReaderPort(sample_record())
    raw = port.files[CATALOGUE]
    port.files[CATALOGUE] = b" " + raw

    with pytest.raises(
        MemoryReadError,
        match="memory catalogue is not canonical JSON",
    ):
        MemoryReader(port).list_interactions()


def test_memory_reader_snapshots_explicit_local_readers_once() -> None:
    delegate = ReaderPort(sample_record())

    class OneShotLocalPort:
        network_backed = False

        def __init__(self) -> None:
            self.streaming_getter_reads = 0
            self.branch_getter_reads = 0
            self.read_calls: list[tuple[str, str]] = []

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            if self.streaming_getter_reads > 1:
                raise AssertionError("local streaming reader descriptor was resolved twice")
            return self._read_file_streaming

        def _read_file_streaming(self, commit_sha: str, path: str):
            self.read_calls.append((commit_sha, path))
            return delegate.read_file(commit_sha, path)

        @property
        def branch_head(self):
            self.branch_getter_reads += 1
            if self.branch_getter_reads > 1:
                raise AssertionError("local branch-head descriptor was resolved twice")
            return self._branch_head

        def _branch_head(self, branch: str = BRANCH) -> str:
            return delegate.branch_head(branch)

    port = OneShotLocalPort()
    reader = MemoryReader(port)

    first = reader.restore_session("session-restored")
    second = reader.restore_session("session-restored")

    assert first["records"][0]["entries"][0]["content"].startswith("We decided")
    assert second["records"][0]["entries"][0]["content"].startswith("We decided")
    assert port.streaming_getter_reads == 1
    assert port.branch_getter_reads == 1
    assert len(port.read_calls) >= 4

def test_memory_reader_local_reader_falls_back_when_streaming_descriptor_raises() -> None:
    delegate = ReaderPort(sample_record())

    class LocalPortWithUnavailableStreamingReader:
        network_backed = False

        def __init__(self) -> None:
            self.streaming_getter_reads = 0
            self.exact_getter_reads = 0
            self.branch_getter_reads = 0
            self.read_calls: list[tuple[str, str]] = []

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            raise RuntimeError("optional local streaming reader is unavailable")

        @property
        def read_file(self):
            self.exact_getter_reads += 1
            if self.exact_getter_reads > 1:
                raise AssertionError("local exact reader descriptor was resolved twice")
            return self._read_file

        def _read_file(self, commit_sha: str, path: str):
            self.read_calls.append((commit_sha, path))
            return delegate.read_file(commit_sha, path)

        @property
        def branch_head(self):
            self.branch_getter_reads += 1
            if self.branch_getter_reads > 1:
                raise AssertionError("local branch-head descriptor was resolved twice")
            return self._branch_head

        def _branch_head(self, branch: str = BRANCH) -> str:
            return delegate.branch_head(branch)

    port = LocalPortWithUnavailableStreamingReader()
    reader = MemoryReader(port)
    restored = reader.restore_session("session-restored")

    assert restored["records"][0]["entries"][0]["content"].startswith("We decided")
    assert port.streaming_getter_reads == 1
    assert port.exact_getter_reads == 1
    assert port.branch_getter_reads == 1
    assert len(port.read_calls) >= 2


def test_memory_reader_exact_commit_does_not_resolve_local_branch_head() -> None:
    delegate = ReaderPort(sample_record())

    class ExactCommitOnlyLocalPort:
        network_backed = False

        @property
        def branch_head(self):
            raise AssertionError("an exact commit read must not resolve branch_head")

        @property
        def read_file_streaming(self):
            return self._read_file_streaming

        def _read_file_streaming(self, commit_sha: str, path: str):
            return delegate.read_file(commit_sha, path)

    reader = MemoryReader(ExactCommitOnlyLocalPort())
    head, catalogue = reader._snapshot(HEAD)

    assert head == HEAD
    assert catalogue["branch"] == BRANCH




@pytest.mark.parametrize(
    ("network_marker", "is_network_marker"),
    [
        (False, 1),
        (False, "false"),
        (0, False),
    ],
)
def test_reader_rejects_malformed_network_markers_before_local_io(
    network_marker: object,
    is_network_marker: object,
) -> None:
    class InvalidMarkerPort:
        network_backed = network_marker
        is_network_backed = is_network_marker

        def __init__(self) -> None:
            self.local_branch_head_reads = 0
            self.local_file_reads = 0

        def branch_head(self, branch=BRANCH):
            self.local_branch_head_reads += 1
            return HEAD

        def read_file(self, commit_sha, path):
            self.local_file_reads += 1
            return None

    port = InvalidMarkerPort()
    reader = MemoryReader(port)

    with pytest.raises(MemoryReadError, match="budget-aware branch-head reader"):
        reader._snapshot()

    assert reader._network_backed is True
    assert port.local_branch_head_reads == 0
    assert port.local_file_reads == 0




def test_reader_normalizes_deep_packaged_catalogue_schema_recursion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import reader as reader_module

    class DeepSchemaResource:
        def joinpath(self, *_parts: str):
            return self

        def read_bytes(self) -> bytes:
            return b"[" * 2_000 + b"0" + b"]" * 2_000

    monkeypatch.setattr(
        reader_module,
        "files",
        lambda _package: DeepSchemaResource(),
    )
    reader_module._catalogue_v2_validator.cache_clear()
    try:
        with pytest.raises(
            MemoryReadError,
            match="packaged v2 catalogue schema is missing or invalid",
        ):
            reader_module._catalogue_v2_validator()
    finally:
        reader_module._catalogue_v2_validator.cache_clear()
