import json
import sys

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.reader import MemoryReadError, MemoryReader


BRANCH = "sfra-memory"
HEAD = "1" * 40
CATALOGUE = "memory/v1/catalogue/current.json"


class ReaderPort:
    def __init__(self, record):
        self.files = {}
        raw = canonical_json_bytes(record)
        digest = content_digest(raw)
        self.files[f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"] = raw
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
    ("failure", "message"),
    [
        ("lookup", "memory branch-head capability lookup failed"),
        ("read", "memory branch-head read failed"),
    ],
)
def test_reader_normalizes_branch_head_capability_failures_before_catalogue_io(
    failure: str,
    message: str,
) -> None:
    delegate = ReaderPort(sample_record())

    class FailingBranchHeadPort:
        def __init__(self) -> None:
            self.read_paths: list[str] = []

        @property
        def branch_head(self):
            if failure == "lookup":
                raise RuntimeError("untrusted branch-head capability getter")
            return self._read_branch_head

        def _read_branch_head(self, branch: str = BRANCH) -> str:
            raise RuntimeError("untrusted branch-head adapter exception")

        def read_file(self, commit_sha: str, path: str):
            self.read_paths.append(path)
            return delegate.read_file(commit_sha, path)

    port = FailingBranchHeadPort()
    with pytest.raises(MemoryReadError, match=message) as exc:
        MemoryReader(port)._snapshot()

    assert "untrusted " not in str(exc.value)
    assert port.read_paths == []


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
        match="memory catalogue is not canonical JSON",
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
        match="memory object is not canonical JSON",
    ):
        MemoryReader(port).list_interactions()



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


def test_reader_json_object_rejects_non_finite_json_numbers() -> None:
    with pytest.raises(MemoryReadError, match="is not valid UTF-8 JSON"):
        MemoryReader._json_object(b'{"value":NaN}', "synthetic object")
    with pytest.raises(MemoryReadError, match="is not valid UTF-8 JSON"):
        MemoryReader._json_object(b'{"value":1e10000}', "synthetic object")



def test_reader_rejects_hostile_bytes_subclass_at_exact_read_boundary() -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")
        def __bool__(self):
            raise AssertionError("caller-defined __bool__ must not run")
        def decode(self, *args, **kwargs):
            raise AssertionError("caller-defined decode must not run")

    port = ReaderPort(sample_record())
    original_read = port.read_file

    def hostile_read(commit_sha, path):
        raw = original_read(commit_sha, path)
        if path == CATALOGUE and raw is not None:
            return HostileBytes(raw)
        return raw

    port.read_file = hostile_read
    with pytest.raises(
        MemoryReadError,
        match="exact-commit memory read did not return exact bytes",
    ):
        MemoryReader(port).list_interactions()


def test_interaction_transcript_projector_rejects_hostile_bytes_before_decode() -> None:
    from sfra_memory.reader import _JsonArrayObjectProjector

    class HostileBytes(bytes):
        def decode(self, *args, **kwargs):
            raise AssertionError("caller-defined decode must not run")

    projected = []
    projector = _JsonArrayObjectProjector(projected.append)
    with pytest.raises(
        MemoryReadError,
        match="interaction transcript chunk is not exact bytes",
    ):
        projector.feed(HostileBytes(b"[]"))
    assert projected == []



@pytest.mark.parametrize(
    "capability",
    ("read_file_streaming", "read_file"),
)
def test_reader_normalizes_unreadable_exact_read_capability_properties_before_io(
    capability: str,
) -> None:
    delegate = ReaderPort(sample_record())

    class UnreadableExactReadPort:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def _tracked_read(self, commit_sha: str, path: str):
            self.calls.append(path)
            return delegate.read_file(commit_sha, path)

        @property
        def read_file_streaming(self):
            if capability == "read_file_streaming":
                raise RuntimeError("untrusted streaming reader capability getter")
            return None

        @property
        def read_file(self):
            if capability == "read_file":
                raise RuntimeError("untrusted exact reader capability getter")
            return self._tracked_read

    port = UnreadableExactReadPort()
    reader = MemoryReader(port)
    with pytest.raises(
        MemoryReadError,
        match="exact-commit memory reader capability lookup failed",
    ) as exc:
        reader._read_exact_file(HEAD, CATALOGUE)

    assert "untrusted " not in str(exc.value)
    assert port.calls == []


def test_reader_normalizes_exact_read_adapter_failures() -> None:
    delegate = ReaderPort(sample_record())

    class FailingExactReadPort:
        def read_file_streaming(self, commit_sha: str, path: str):
            raise RuntimeError("untrusted exact read failure")

        def read_file(self, commit_sha: str, path: str):
            raise AssertionError("streaming reader should be selected")

    with pytest.raises(MemoryReadError, match="exact-commit memory read failed") as exc:
        MemoryReader(FailingExactReadPort())._read_exact_file(HEAD, CATALOGUE)

    assert "untrusted " not in str(exc.value)

def test_reader_rejects_hostile_bytes_subclass_from_streaming_reader() -> None:
    class HostileBytes(bytes):
        def decode(self, *args, **kwargs):
            raise AssertionError("caller-defined decode must not run")

    port = ReaderPort(sample_record())

    def hostile_streaming_read(commit_sha, path):
        assert commit_sha == HEAD
        assert path == CATALOGUE
        return HostileBytes(port.read_file(commit_sha, path))

    port.read_file_streaming = hostile_streaming_read

    with pytest.raises(
        MemoryReadError,
        match="exact-commit memory read did not return exact bytes",
    ):
        MemoryReader(port).list_interactions()

def test_reader_normalizes_streaming_reader_capability_getter_failure() -> None:
    class UnreadableStreamingReaderPort(ReaderPort):
        @property
        def read_file_streaming(self):
            raise RuntimeError("untrusted streaming-reader capability getter")

    with pytest.raises(
        MemoryReadError,
        match="exact-commit memory reader capability lookup failed",
    ):
        MemoryReader(UnreadableStreamingReaderPort(sample_record())).list_interactions()



def _budgeted_network_reader_port():
    catalogue = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v1",
        "schema_version": 1,
        "generation": 0,
        "branch": BRANCH,
        "root": "memory/v1",
        "knowledge_records": [],
        "interaction_records": [],
        "facet_assignments": [],
        "computation_artifacts": [],
    })

    class BudgetedNetworkReaderPort:
        network_backed = True

        def __init__(self):
            self.files = {CATALOGUE: catalogue}
            self.api_budget = None
            self.tree_budget = None
            self.file_reads = []

        def branch_head_with_budget(self, branch, *, request_budget):
            assert branch == BRANCH
            self.api_budget = request_budget
            request_budget.consume()
            return HEAD

        def read_file_streaming_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert commit_sha == HEAD
            self.api_budget = request_budget
            self.tree_budget = tree_get_budget
            tree_get_budget.consume()
            request_budget.consume()
            # Record only a request that passed both budget admissions.
            self.file_reads.append(path)
            return self.files.get(path)

    return BudgetedNetworkReaderPort()


def test_network_backed_reader_shares_api_and_tree_get_budget_across_snapshot_reads():
    port = _budgeted_network_reader_port()
    reader = MemoryReader(port, max_api_gets=8)

    result = reader.read_catalogue_page("knowledge_records")

    assert result["items"] == []
    assert port.file_reads == [CATALOGUE]
    assert port.api_budget is not None
    assert port.tree_budget is not None
    assert port.tree_budget.parent is port.api_budget
    assert port.api_budget.used == 3
    assert port.tree_budget.used == 1


def test_network_backed_reader_fails_closed_when_branch_and_tree_exhaust_shared_budget():
    port = _budgeted_network_reader_port()
    reader = MemoryReader(port, max_api_gets=1)

    with pytest.raises(MemoryReadError, match="shared GitHub GET budget"):
        reader.read_catalogue_page("knowledge_records")

    assert port.api_budget is not None
    assert port.tree_budget is not None
    assert port.api_budget.used == 1
    assert port.tree_budget.used == 0
    assert port.file_reads == []


@pytest.mark.parametrize("invalid_limit", [True, 0, -1, 4097, 1.5, "10"])
def test_memory_reader_rejects_invalid_shared_get_budget(invalid_limit):
    port = _budgeted_network_reader_port()
    with pytest.raises(MemoryReadError, match="maximum MemoryReader API GETs"):
        MemoryReader(port, max_api_gets=invalid_limit)

    assert port.api_budget is None
    assert port.tree_budget is None
    assert port.file_reads == []


def test_memory_read_cli_commands_expose_shared_get_budget():
    from sfra_memory.cli import _parser

    parser = _parser()
    commands = [
        ("query-artifacts", []),
        ("query-knowledge", []),
        ("list-entities", []),
        ("resolve-entity", ["--identifier", "entity:test"]),
        ("query-relations", []),
        ("query-memory", []),
        ("facet-review-queue", []),
        ("facet-review-preview", ["--assignment-id", "sha256:" + "a" * 64, "--outcome", "confirmed"]),
    ]
    for command, extra in commands:
        defaults = parser.parse_args([command, *extra])
        explicit = parser.parse_args([command, *extra, "--max-api-gets", "37"])
        assert defaults.max_api_gets == 800
        assert explicit.max_api_gets == 37




@pytest.mark.parametrize(
    "capability",
    ("branch_head_with_budget", "read_file_streaming_with_budget"),
)
def test_network_reader_normalizes_budgeted_capability_getter_failures(
    capability: str,
) -> None:
    class UnreadableBudgetedReaderPort:
        network_backed = True

        def __init__(self) -> None:
            self.calls: list[str] = []

        def _branch(self, branch: str, *, request_budget):
            self.calls.append("branch")
            return HEAD

        def _read(
            self,
            commit_sha: str,
            path: str,
            *,
            tree_get_budget,
            request_budget,
        ):
            self.calls.append("read")
            return None

        @property
        def branch_head_with_budget(self):
            if capability == "branch_head_with_budget":
                raise RuntimeError("untrusted branch capability getter")
            return self._branch

        @property
        def read_file_streaming_with_budget(self):
            if capability == "read_file_streaming_with_budget":
                raise RuntimeError("untrusted exact-path capability getter")
            return self._read

    port = UnreadableBudgetedReaderPort()
    reader = MemoryReader(port)
    with pytest.raises(MemoryReadError, match="MemoryReader capability lookup failed") as exc:
        if capability == "branch_head_with_budget":
            reader.port.branch_head(BRANCH)
        else:
            reader.port.read_file_streaming(HEAD, CATALOGUE)

    assert "untrusted " not in str(exc.value)
    assert port.calls == []


def test_network_reader_snapshots_branch_and_file_capabilities_once() -> None:
    delegate = ReaderPort(sample_record())

    class OneShotNetworkReaderPort:
        def __init__(self) -> None:
            self.lookups: dict[str, int] = {}
            self.budgets: list[object] = []

        def __getattr__(self, name):
            if name in {"network_backed", "is_network_backed"}:
                raise AttributeError(name)
            if name in {"branch_head_with_budget", "read_file_streaming_with_budget"}:
                count = self.lookups.get(name, 0) + 1
                self.lookups[name] = count
                if count > 1:
                    raise RuntimeError(f"{name} descriptor was resolved twice")
                if name == "branch_head_with_budget":
                    return self._branch_head_with_budget
                return self._read_file_streaming_with_budget
            return getattr(delegate, name)

        def _branch_head_with_budget(self, branch=BRANCH, *, request_budget):
            assert branch == BRANCH
            self.budgets.append(request_budget)
            request_budget.consume()
            return HEAD

        def _read_file_streaming_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert commit_sha == HEAD
            self.budgets.append(request_budget)
            tree_get_budget.consume()
            return delegate.read_file(commit_sha, path)

    port = OneShotNetworkReaderPort()
    reader = MemoryReader(port)
    assert reader.port.branch_head(BRANCH) == HEAD
    assert reader.port.read_file_streaming(HEAD, CATALOGUE) == delegate.files[CATALOGUE]
    assert reader.port.read_file_streaming(HEAD, CATALOGUE) == delegate.files[CATALOGUE]

    assert port.lookups == {
        "branch_head_with_budget": 1,
        "read_file_streaming_with_budget": 1,
    }
    assert len(port.budgets) == 3
    shared_budget = port.budgets[0]
    assert all(budget is shared_budget for budget in port.budgets)
    assert shared_budget.used == 3


def test_unmarked_network_reader_with_incomplete_capabilities_fails_closed_before_local_fallback() -> None:
    delegate = ReaderPort(sample_record())

    class UnmarkedBudgetOnlyPort:
        def __init__(self) -> None:
            self.local_reads = 0

        def __getattr__(self, name):
            if name in {"network_backed", "is_network_backed"}:
                raise AttributeError(name)
            if name == "branch_head_with_budget":
                return None
            if name == "read_file_streaming_with_budget":
                return self._read_file_streaming_with_budget
            if name == "read_file_streaming":
                return self._local_read
            if name == "read_file":
                return self._local_read
            raise AttributeError(name)

        def _read_file_streaming_with_budget(self, *args, **kwargs):
            raise AssertionError("an incomplete network adapter must fail at branch preflight")

        def _local_read(self, *args, **kwargs):
            self.local_reads += 1
            return delegate.read_file(*args)

    port = UnmarkedBudgetOnlyPort()
    reader = MemoryReader(port)
    with pytest.raises(MemoryReadError, match="budget-aware branch-head reader"):
        reader.port.branch_head(BRANCH)
    assert port.local_reads == 0


def test_memory_reader_network_classification_does_not_read_untrusted_class_attribute() -> None:
    from sfra_memory.reader import _memory_reader_network_capabilities

    class HostilePort:
        network_backed = True

        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be read")

        def branch_head_with_budget(self, *args, **kwargs):
            raise AssertionError("classification must not execute branch-head reads")

        def read_file_streaming_with_budget(self, *args, **kwargs):
            raise AssertionError("classification must not execute exact-path reads")

    network_backed, branch_reader, file_reader = _memory_reader_network_capabilities(
        HostilePort()
    )
    assert network_backed is True
    assert callable(branch_reader)
    assert callable(file_reader)




def test_memory_reader_preserves_explicit_local_port_without_reading_instance_class() -> None:
    delegate = ReaderPort(sample_record())

    class HostileLocalPort:
        network_backed = False

        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be read")

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = HostileLocalPort()
    reader = MemoryReader(port)
    assert reader.port is port

    restored = reader.restore_session("session-restored")
    assert restored["records"][0]["entries"][0]["content"].startswith(
        "We decided"
    )



def test_budgeted_reader_port_rejects_hostile_bytes_from_nested_index_reads() -> None:
    from sfra_memory.reader import _BudgetedMemoryReaderPort

    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __bool__(self):
            raise AssertionError("caller-defined __bool__ must not run")

        def decode(self, *args, **kwargs):
            raise AssertionError("caller-defined decode must not run")

    def hostile_exact_reader(
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget,
    ):
        assert commit_sha == HEAD
        assert path == "memory/v1/ledger/v3/nodes/hostile.json"
        return HostileBytes(b"x")

    port = _BudgetedMemoryReaderPort(
        object(),
        8,
        branch_head_reader=lambda *_args, **_kwargs: HEAD,
        exact_path_reader=hostile_exact_reader,
    )

    with pytest.raises(
        MemoryReadError,
        match="exact memory file read did not return exact bytes",
    ):
        port.read_file_streaming(
            HEAD,
            "memory/v1/ledger/v3/nodes/hostile.json",
        )



def test_reader_json_object_rejects_hostile_bytes_before_bool_len_or_decode() -> None:
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("hostile Reader bytes __bool__ executed")

        def __len__(self):
            raise AssertionError("hostile Reader bytes __len__ executed")

        def decode(self, *args, **kwargs):
            raise AssertionError("hostile Reader bytes decode executed")

    with pytest.raises(MemoryReadError, match="exact built-in bytes"):
        MemoryReader._json_object(HostileBytes(b"{}"), "hostile Reader object")



def test_reader_normalizes_memory_read_error_from_untrusted_exact_reader() -> None:
    class FailingExactReadPort:
        def read_file_streaming(self, commit_sha: str, path: str):
            raise MemoryReadError("untrusted adapter supplied a forged reader error")

    with pytest.raises(MemoryReadError, match="exact-commit memory read failed") as exc:
        MemoryReader(FailingExactReadPort())._read_exact_file(HEAD, CATALOGUE)

    assert "untrusted " not in str(exc.value)


def test_reader_rejects_hostile_class_attribute_from_branch_head_before_catalogue_io() -> None:
    class HostileHead:
        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be read")

    class Port:
        def __init__(self) -> None:
            self.read_paths: list[str] = []

        def branch_head(self, branch: str = BRANCH):
            return HostileHead()

        def read_file(self, commit_sha: str, path: str):
            self.read_paths.append(path)
            return b"{}"

    port = Port()
    with pytest.raises(MemoryReadError, match="memory commit identity is invalid"):
        MemoryReader(port)._snapshot()

    assert port.read_paths == []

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


def test_memory_reader_json_object_rejects_ambiguous_or_over_bound_json(raw: bytes) -> None:
    with pytest.raises(
        MemoryReadError,
        match="synthetic reader object is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        MemoryReader._json_object(raw, "synthetic reader object")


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



def _typed_entity_revision_reader_port():
    from sfra_memory.entity_registry import entity_id_for

    files = {}
    taxonomy = {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "typed-entities",
        "version": 1,
        "status": "review",
        "facets": [{
            "facet_id": "entity.kind",
            "parent_id": None,
            "label": "Entity kind",
            "definition": "Classification of a stable entity identity.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{"value_id": "person", "label": "Person"}],
            "applies_to": ["entity"],
            "cardinality": "many",
        }],
    }
    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_digest = content_digest(taxonomy_raw)
    taxonomy_path = "memory/v1/taxonomy/typed-entities-v1.json"
    files[taxonomy_path] = taxonomy_raw

    identity = {
        "namespace": "sfra",
        "entity_type": "person",
        "identity_key": "fixture/person/ada",
    }
    entity_id = entity_id_for(**identity)

    def entity_record(label, created_at, supersedes=None):
        record = {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "record_kind": "entity",
            "created_at": created_at,
            "source": None,
            "body": {
                "label": label,
                "content": "Synthetic entity description.",
                "entity": {
                    "entity_id": entity_id,
                    **identity,
                    "preferred_label": label,
                    "aliases": [],
                },
            },
            "facet_assignments": [],
            "provenance": [{"origin": "synthetic_fixture"}],
        }
        if supersedes is not None:
            record["supersedes"] = supersedes
        record["record_id"] = logical_record_id(record, "record_id")
        return record

    first = entity_record("Ada", "2026-12-09T12:00:00Z")
    legacy = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "entity",
            "target_id": entity_id,
            "content_hash": None,
            "source_commit_sha": None,
        },
        "taxonomy": {
            "taxonomy_id": "typed-entities",
            "version": 1,
            "taxonomy_sha256": taxonomy_digest,
        },
        "facet_id": "entity.kind",
        "value": "person",
        "state": "proposed",
        "origin": "model",
        "confidence": 0.9,
        "created_at": "2026-12-11T12:00:00Z",
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "evidence": [{"evidence_type": "rule", "reference": "synthetic-legacy-revision-test"}],
        "review": None,
    }
    legacy["assignment_id"] = logical_record_id(legacy, "assignment_id")

    def add_object(value):
        raw = canonical_json_bytes(value)
        digest = content_digest(raw)
        files[f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"] = raw
        return digest

    legacy_digest = add_object(legacy)
    # The old immutable record may retain a hashless assignment reference.
    # Its stable identity remains valid, while the assignment is surfaced on
    # the latest revision in the Reader projection.
    first["facet_assignments"] = [legacy_digest]
    first.pop("record_id")
    first["record_id"] = logical_record_id(first, "record_id")
    latest = entity_record(
        "Ada Lovelace",
        "2026-12-10T12:00:00Z",
        supersedes=first["record_id"],
    )
    first_digest = add_object(first)
    latest_digest = add_object(latest)

    exact = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "entity",
            "target_id": entity_id,
            "content_hash": first_digest,
            "source_commit_sha": None,
        },
        "taxonomy": {
            "taxonomy_id": "typed-entities",
            "version": 1,
            "taxonomy_sha256": taxonomy_digest,
        },
        "facet_id": "entity.kind",
        "value": "person",
        "state": "proposed",
        "origin": "model",
        "confidence": 0.9,
        "created_at": "2026-12-11T12:00:01Z",
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "evidence": [{"evidence_type": "rule", "reference": "synthetic-exact-revision-test"}],
        "review": None,
    }
    exact["assignment_id"] = logical_record_id(exact, "assignment_id")
    exact_digest = add_object(exact)

    head = "2" * 40
    files[CATALOGUE] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v1",
        "schema_version": 1,
        "generation": 4,
        "branch": BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "typed-entities",
            "version": 1,
            "path": taxonomy_path,
            "sha256": taxonomy_digest,
            "status": "review",
        },
        "source_snapshots": [],
        "computation_artifacts": [],
        "knowledge_records": [first_digest, latest_digest],
        "interaction_records": [],
        "facet_assignments": [legacy_digest, exact_digest],
        "event_head": {
            "sequence": 4,
            "event_id": "typed-entity-revision",
            "event_sha256": "sha256:" + "d" * 64,
        },
        "updated_at": "2026-12-11T12:00:00Z",
    })

    class Port:
        def branch_head(self, branch="sfra-memory"):
            assert branch == BRANCH
            return head

        def read_file(self, commit_sha, path):
            assert commit_sha == head
            return files.get(path)

    return Port(), first["record_id"], latest["record_id"], exact, legacy


def test_typed_entity_assignments_resolve_exact_and_legacy_revision_targets():
    port, first_id, latest_id, exact, legacy = _typed_entity_revision_reader_port()

    records = MemoryReader(port).list_knowledge_records()

    assert [item["record"]["record_id"] for item in records] == [
        first_id,
        latest_id,
    ]
    assert records[0]["facet_assignments"] == [exact]
    assert records[1]["facet_assignments"] == [legacy]


def test_typed_relation_assignments_resolve_exact_and_legacy_revision_targets():
    relation_id = "rel:synthetic-stable"
    prior = {
        "record_kind": "relation",
        "record_id": "sha256:" + "1" * 64,
        "body": {"relation": {"relation_id": relation_id}},
    }
    latest = {
        "record_kind": "relation",
        "record_id": "sha256:" + "2" * 64,
        "body": {"relation": {"relation_id": relation_id}},
    }
    legacy_assignment = {
        "target": {"target_type": "relation", "target_id": relation_id, "content_hash": None}
    }
    exact_assignment = {
        "target": {
            "target_type": "relation",
            "target_id": relation_id,
            "content_hash": "sha256:" + "1" * 64,
        }
    }

    assert not MemoryReader._assignment_targets_record(
        legacy_assignment,
        prior,
        object_sha256="sha256:" + "1" * 64,
        legacy_latest_object_sha256="sha256:" + "2" * 64,
    )
    assert MemoryReader._assignment_targets_record(
        legacy_assignment,
        latest,
        object_sha256="sha256:" + "2" * 64,
        legacy_latest_object_sha256="sha256:" + "2" * 64,
    )
    assert MemoryReader._assignment_targets_record(
        exact_assignment,
        prior,
        object_sha256="sha256:" + "1" * 64,
        legacy_latest_object_sha256="sha256:" + "2" * 64,
    )
    assert not MemoryReader._assignment_targets_record(
        exact_assignment,
        latest,
        object_sha256="sha256:" + "2" * 64,
        legacy_latest_object_sha256="sha256:" + "2" * 64,
    )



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




def test_reader_attaches_entity_and_relation_assignments_to_exact_typed_records() -> None:
    from sfra_memory.entity_registry import entity_id_for, relation_id_for

    port = ReaderPort(sample_record())
    taxonomy_created_at = "2026-12-09T12:00:00Z"
    taxonomy = {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "reader.typed-fixture",
        "version": 1,
        "status": "active",
        "facets": [
            {
                "facet_id": "entity.kind",
                "parent_id": None,
                "label": "Entity kind",
                "definition": "A stable entity classification.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "person", "label": "Person"}],
                "applies_to": ["entity"],
                "cardinality": "many",
            },
            {
                "facet_id": "relation.kind",
                "parent_id": None,
                "label": "Relation kind",
                "definition": "A stable relation classification.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "membership", "label": "Membership"}],
                "applies_to": ["relation"],
                "cardinality": "many",
            },
        ],
    }
    taxonomy_path = "memory/v1/taxonomy/reader-typed-fixture.json"
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_digest = content_digest(taxonomy_bytes)
    port.files[taxonomy_path] = taxonomy_bytes

    def add_object(value):
        raw = canonical_json_bytes(value)
        digest = content_digest(raw)
        port.files[
            f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"
        ] = raw
        return digest

    def make_entity(
        identity_key: str,
        label: str,
        created_at: str,
        *,
        supersedes: str | None = None,
    ):
        identity = {
            "namespace": "reader-fixture",
            "entity_type": "person",
            "identity_key": identity_key,
        }
        entity = {
            "entity_id": entity_id_for(**identity),
            **identity,
            "preferred_label": label,
            "aliases": [],
        }
        record = {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "record_kind": "entity",
            "created_at": created_at,
            "source": None,
            "body": {
                "label": label,
                "content": "Synthetic entity fixture.",
                "entity": entity,
            },
            "facet_assignments": [],
            "provenance": [{"origin": "synthetic_reader_test"}],
        }
        if supersedes is not None:
            record["supersedes"] = supersedes
        record["record_id"] = logical_record_id(record, "record_id")
        return record

    ada_v1 = make_entity(
        "reader/person/ada",
        "Synthetic Ada",
        "2026-12-09T11:00:00Z",
    )
    ada_v2 = make_entity(
        "reader/person/ada",
        "Synthetic Ada Lovelace",
        "2026-12-09T12:00:00Z",
        supersedes=ada_v1["record_id"],
    )
    bob = make_entity(
        "reader/person/bob",
        "Synthetic Bob",
        "2026-12-09T12:00:00Z",
    )
    ada_id = ada_v1["body"]["entity"]["entity_id"]
    bob_id = bob["body"]["entity"]["entity_id"]

    relation_type = "member_of"
    relation_id = relation_id_for(relation_type, ada_id, bob_id, {})
    relation_record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "relation",
        "created_at": taxonomy_created_at,
        "source": None,
        "body": {
            "label": "Synthetic membership relation",
            "content": "Synthetic relation fixture.",
            "relation": {
                "relation_id": relation_id,
                "relation_type": relation_type,
                "source_entity_id": ada_id,
                "target_entity_id": bob_id,
                "qualifiers": {},
            },
        },
        "facet_assignments": [],
        "provenance": [{"origin": "synthetic_reader_test"}],
    }
    relation_record["record_id"] = logical_record_id(
        relation_record,
        "record_id",
    )

    ada_v1_digest = add_object(ada_v1)
    ada_v2_digest = add_object(ada_v2)
    bob_digest = add_object(bob)
    relation_digest = add_object(relation_record)

    def make_assignment(
        target_type: str,
        target_id: str,
        facet_id: str,
        value: str,
        *,
        content_hash: str | None = None,
    ):
        assignment = {
            "format": "sfra.facet-assignment.v1",
            "schema_version": 1,
            "target": {
                "target_type": target_type,
                "target_id": target_id,
                "content_hash": content_hash,
                "source_commit_sha": None,
            },
            "taxonomy": {
                "taxonomy_id": taxonomy["taxonomy_id"],
                "version": taxonomy["version"],
                "taxonomy_sha256": taxonomy_digest,
            },
            "facet_id": facet_id,
            "value": value,
            "state": "proposed",
            "origin": "model",
            "confidence": 0.91,
            "created_at": taxonomy_created_at,
            "valid_from": None,
            "valid_until": None,
            "supersedes": None,
            "evidence": [{"evidence_type": "rule", "reference": "reader-test"}],
            "review": None,
        }
        assignment["assignment_id"] = logical_record_id(
            assignment,
            "assignment_id",
        )
        return assignment

    # Legacy hashless references resolve only onto the latest stable revision.
    entity_assignment = make_assignment(
        "entity",
        ada_id,
        "entity.kind",
        "person",
    )
    # New references bind to the exact immutable object, not just the stable ID.
    relation_assignment = make_assignment(
        "relation",
        relation_id,
        "relation.kind",
        "membership",
        content_hash=relation_digest,
    )
    entity_assignment_digest = add_object(entity_assignment)
    relation_assignment_digest = add_object(relation_assignment)

    port.files[CATALOGUE] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v1",
        "schema_version": 1,
        "generation": 6,
        "branch": BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": taxonomy["taxonomy_id"],
            "version": taxonomy["version"],
            "path": taxonomy_path,
            "sha256": taxonomy_digest,
            "status": "active",
        },
        "source_snapshots": [],
        "computation_artifacts": [],
        "knowledge_records": [
            ada_v1_digest,
            ada_v2_digest,
            bob_digest,
            relation_digest,
        ],
        "interaction_records": [],
        "facet_assignments": [
            entity_assignment_digest,
            relation_assignment_digest,
        ],
        "event_head": {
            "sequence": 1,
            "event_id": "reader-typed-assignment-test",
            "event_sha256": "sha256:" + "d" * 64,
        },
        "updated_at": taxonomy_created_at,
    })

    records = MemoryReader(port).list_knowledge_records()
    by_id = {item["record"]["record_id"]: item for item in records}
    assert by_id[ada_v1["record_id"]]["facet_assignments"] == []
    assert by_id[ada_v2["record_id"]]["facet_assignments"] == [entity_assignment]
    assert by_id[relation_record["record_id"]]["facet_assignments"] == [relation_assignment]
    assert by_id[bob["record_id"]]["facet_assignments"] == []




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



