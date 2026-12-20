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





@pytest.mark.parametrize("commit_sha", [None, HEAD])
def test_catalogue_page_charges_snapshot_reads_to_shared_get_budget(
    monkeypatch,
    commit_sha,
) -> None:
    import sfra_memory.reader as reader_module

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
            # One exact-path Tree GET and one blob GET are both charged to
            # the same invocation budget, as in the production adapter.
            tree_get_budget.consume()
            request_budget.consume()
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
        match="network-backed Catalogue pages require read_file_streaming_with_budget",
    ):
        MemoryReader(port).read_catalogue_page(
            "interaction_records",
            limit=10,
        )

    assert port.branch_head_calls == []
    assert port.read_calls == []

