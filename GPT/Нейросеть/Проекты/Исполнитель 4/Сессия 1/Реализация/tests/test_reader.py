import json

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
        match="exact-commit memory streaming-reader capability lookup failed",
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

        def __init__(self) -> None:
            self.files = {CATALOGUE: catalogue}
            self.api_budget = None
            self.tree_budget = None
            self.file_reads: list[str] = []
            self.branch_head_calls = 0

        def branch_head_with_budget(self, branch: str, *, request_budget):
            assert branch == BRANCH
            self.branch_head_calls += 1
            self.api_budget = request_budget
            request_budget.consume()
            return HEAD

        def read_file_streaming_with_budget(
            self,
            commit_sha: str,
            path: str,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert commit_sha == HEAD
            self.api_budget = request_budget
            self.tree_budget = tree_get_budget
            # One exact read models one uncached Tree request plus one blob
            # request. Tree consumption also charges its linked API parent.
            tree_get_budget.consume()
            request_budget.consume()
            self.file_reads.append(path)
            return self.files.get(path)

    return BudgetedNetworkReaderPort()


def test_network_backed_reader_shares_one_api_budget_across_branch_and_snapshot_reads() -> None:
    port = _budgeted_network_reader_port()
    reader = MemoryReader(port, max_api_gets=8)

    # The CLI resolves an optional moving branch through this same proxy.
    commit_sha = reader.port.branch_head(BRANCH)
    page = reader.read_catalogue_page(
        "knowledge_records",
        commit_sha=commit_sha,
    )

    assert page["items"] == []
    assert port.branch_head_calls == 1
    assert port.file_reads == [CATALOGUE]
    assert port.api_budget is not None
    assert port.tree_budget is not None
    assert port.tree_budget.parent is port.api_budget
    assert port.api_budget.used == 3
    assert port.tree_budget.used == 1


def test_network_backed_reader_stops_before_exact_read_when_shared_api_budget_is_exhausted() -> None:
    port = _budgeted_network_reader_port()
    reader = MemoryReader(port, max_api_gets=1)

    assert reader.port.branch_head(BRANCH) == HEAD
    with pytest.raises(MemoryReadError, match="shared GitHub GET budget"):
        reader.read_catalogue_page(
            "knowledge_records",
            commit_sha=HEAD,
        )

    assert port.api_budget is not None
    assert port.tree_budget is not None
    assert port.api_budget.used == 1
    assert port.tree_budget.used == 0
    assert port.file_reads == []


@pytest.mark.parametrize("invalid_limit", [True, 0, -1, 4097, 1.5, "10"])
def test_memory_reader_rejects_invalid_shared_api_get_budget_before_adapter_reads(
    invalid_limit,
) -> None:
    port = _budgeted_network_reader_port()

    with pytest.raises(MemoryReadError, match="maximum MemoryReader API GETs"):
        MemoryReader(port, max_api_gets=invalid_limit)

    assert port.branch_head_calls == 0
    assert port.file_reads == []


def test_memory_reader_keeps_explicit_local_adapters_unwrapped() -> None:
    port = ReaderPort(sample_record())
    reader = MemoryReader(port)
    assert reader.port is port


def test_memory_read_cli_commands_expose_shared_api_get_budget() -> None:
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
        (
            "facet-review-preview",
            ["--assignment-id", "sha256:" + "a" * 64, "--outcome", "confirmed"],
        ),
    ]
    for command, extra in commands:
        defaults = parser.parse_args([command, *extra])
        explicit = parser.parse_args([command, *extra, "--max-api-gets", "37"])
        assert defaults.max_api_gets == 800
        assert explicit.max_api_gets == 37


def test_network_backed_reader_executes_the_same_captured_budget_capabilities_it_classified() -> None:
    delegate = _budgeted_network_reader_port()

    class DynamicBudgetedReaderPort:
        network_backed = True

        def __init__(self) -> None:
            self.read_capability_lookups = 0
            self.branch_capability_lookups = 0
            self.read_calls: list[str] = []
            self.api_budget = None
            self.tree_budget = None

        def __getattr__(self, name):
            if name == "read_file_streaming_with_budget":
                self.read_capability_lookups += 1
                if self.read_capability_lookups == 1:
                    return self._read_file_streaming_with_budget
                return None
            if name == "branch_head_with_budget":
                self.branch_capability_lookups += 1
                if self.branch_capability_lookups == 1:
                    return self._branch_head_with_budget
                return None
            if name in {"is_network_backed", "iter_file_entries", "read_blob_entry"}:
                return None
            raise AttributeError(name)

        def _branch_head_with_budget(self, branch: str, *, request_budget):
            assert branch == BRANCH
            self.api_budget = request_budget
            request_budget.consume()
            return HEAD

        def _read_file_streaming_with_budget(
            self,
            commit_sha: str,
            path: str,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert commit_sha == HEAD
            self.api_budget = request_budget
            self.tree_budget = tree_get_budget
            tree_get_budget.consume()
            request_budget.consume()
            self.read_calls.append(path)
            return delegate.files.get(path)

    port = DynamicBudgetedReaderPort()
    reader = MemoryReader(port, max_api_gets=8)
    commit_sha = reader.port.branch_head(BRANCH)
    page = reader.read_catalogue_page(
        "knowledge_records",
        commit_sha=commit_sha,
    )

    assert page["items"] == []
    assert port.read_capability_lookups == 1
    assert port.branch_capability_lookups == 1
    assert port.read_calls == [CATALOGUE]
    assert port.api_budget is not None
    assert port.tree_budget is not None
    assert port.tree_budget.parent is port.api_budget
    assert port.api_budget.used == 3
