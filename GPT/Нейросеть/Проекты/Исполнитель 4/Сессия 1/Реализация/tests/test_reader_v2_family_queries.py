from __future__ import annotations

import inspect

from datetime import datetime, timedelta, timezone
import json

import pytest

from sfra_memory import reader as reader_module
from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.catalogue_index import INDEX_NODE_PATH_PREFIX, build_catalogue_indexes
from sfra_memory.github_gitdata import MAX_BLOB_BYTES
from sfra_memory.reader import MemoryReadError, MemoryReader


BRANCH = "sfra-memory"
COMMIT = "d" * 40
SOURCE_COMMIT = "e" * 40
CATALOGUE_PATH = "memory/v1/catalogue/current.json"
TAXONOMY_PATH = "memory/v1/taxonomy/sfra.core-v2-review.json"
FAMILIES = (
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
)
PAGE_SIZE = 128

@pytest.mark.parametrize(
    "payload",
    [
        pytest.param((chr(0x00A0) + "[]").encode("utf-8"), id="leading-unicode-whitespace"),
        pytest.param(("[" + chr(0x00A0) + "{}]").encode("utf-8"), id="before-array-item"),
        pytest.param(("[{}," + chr(0x00A0) + "{}]").encode("utf-8"), id="between-array-items"),
        pytest.param(("[]" + chr(0x00A0)).encode("utf-8"), id="trailing-unicode-whitespace"),
    ],
)
def test_compact_transcript_projector_rejects_non_json_whitespace(payload: bytes) -> None:
    projector = reader_module._JsonArrayObjectProjector(lambda _entry: None)

    with pytest.raises(MemoryReadError):
        projector.feed(payload)
        projector.finish()
def test_compact_transcript_projector_decodes_large_entry_once_across_4k_chunks(
    monkeypatch,
) -> None:
    entry = {
        "entry_id": "large-reader-entry",
        "entry_type": "message",
        "content": "x" * (1024 * 1024),
    }
    payload = canonical_json_bytes([entry])
    original_raw_decode = reader_module.json.JSONDecoder.raw_decode
    decoded_lengths: list[int] = []

    def track_large_entry_decodes(decoder, value, idx=0):
        if isinstance(value, str) and "large-reader-entry" in value:
            # Match the unique payload value rather than one exact key/colon
            # serialization. The canonical JSON spelling may evolve without
            # changing the invariant: only the completed large entry is decoded.
            decoded_lengths.append(len(value))
        return original_raw_decode(decoder, value, idx)

    monkeypatch.setattr(
        reader_module.json.JSONDecoder,
        "raw_decode",
        track_large_entry_decodes,
    )
    restored: list[dict] = []
    projector = reader_module._JsonArrayObjectProjector(restored.append)
    chunk_size = 4 * 1024
    for offset in range(0, len(payload), chunk_size):
        projector.feed(payload[offset : offset + chunk_size])
    projector.finish()

    assert restored == [entry]
    assert decoded_lengths == [len(payload) - 2]


class ExactCommitFamilyPort:
    """Candidate-v2 synthetic port with exact-commit reads and no tree listing."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def branch_head(self, branch: str = BRANCH) -> str:
        assert branch == BRANCH
        return COMMIT

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.calls.append((commit_sha, path))
        if commit_sha != COMMIT:
            raise AssertionError("Reader escaped the requested immutable commit")
        return self.files.get(path)

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)


def _created_at(sequence: int) -> str:
    value = datetime(2026, 12, 12, tzinfo=timezone.utc) + timedelta(seconds=sequence)
    return value.isoformat().replace("+00:00", "Z")


def _taxonomy() -> dict:
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "review",
        "facets": [
            {
                "facet_id": "knowledge.topic",
                "parent_id": None,
                "label": "Knowledge topic",
                "definition": "Synthetic knowledge family facet.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "knowledge.topic.one", "label": "One"}],
                "applies_to": ["node"],
                "cardinality": "many",
            },
            {
                "facet_id": "interaction.topic",
                "parent_id": None,
                "label": "Interaction topic",
                "definition": "Synthetic interaction family facet.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "interaction.topic.one", "label": "One"}],
                "applies_to": ["interaction"],
                "cardinality": "many",
            },
            {
                "facet_id": "artifact.topic",
                "parent_id": None,
                "label": "Artifact topic",
                "definition": "Synthetic computation artifact family facet.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "artifact.topic.one", "label": "One"}],
                "applies_to": ["artifact"],
                "cardinality": "many",
            },
        ],
    }


def _knowledge(sequence: int) -> dict:
    marker = f"{sequence:064x}"
    source = {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "commit_sha": SOURCE_COMMIT,
        "scope": "synthetic-reader-v2/",
        "path": f"synthetic-reader-v2/knowledge-{sequence}.md",
        "document_hash": "sha256:" + marker,
        "node_id": f"node-v2-{sequence}",
        "content_hash": "sha256:" + marker,
        "line_start": 1,
        "line_end": 1,
        "heading_path": ["Synthetic"],
    }
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "knowledge_note",
        "created_at": _created_at(sequence),
        "source": source,
        "body": {"label": f"Knowledge {sequence}", "content": "Synthetic fixture."},
        "facet_assignments": [],
        "provenance": [],
        "supersedes": None,
    }
    record["record_id"] = logical_record_id(record, "record_id")
    return record


def _interaction(sequence: int) -> dict:
    record = {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "session_id": "synthetic-session",
        "sequence": sequence,
        "capture_mode": "structured",
        "created_at": _created_at(sequence),
        "participants": [{"participant_id": "user", "role": "user"}],
        "entries": [],
        "state": "open",
        "facet_assignments": [],
    }
    record["interaction_id"] = logical_record_id(record, "interaction_id")
    return record


def _artifact(sequence: int) -> dict:
    marker = f"{sequence + 1000:064x}"
    record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "e2_search_index",
        "created_at": _created_at(sequence),
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": SOURCE_COMMIT,
            "scope": "synthetic-reader-v2/",
            "snapshot_id": "sha256:" + f"{sequence + 2000:064x}",
        },
        "producer": {"component": "E2", "version": "1.0.0"},
        "payload": {
            "media_type": "application/json",
            "sha256": "sha256:" + marker,
            "byte_size": 2,
            "parts": [],
        },
        "node_refs": [],
        "interaction_refs": [],
    }
    record["artifact_id"] = logical_record_id(record, "artifact_id")
    return record


def _assignment(
    taxonomy: dict,
    *,
    target_type: str,
    target_id: str,
    facet_id: str,
    value: str,
    sequence: int,
    content_hash: str | None = None,
) -> dict:
    target = {"target_type": target_type, "target_id": target_id}
    if target_type in {"node", "artifact"}:
        target["content_hash"] = content_hash
        target["source_commit_sha"] = SOURCE_COMMIT
    assignment = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": target,
        "taxonomy": {
            "taxonomy_id": taxonomy["taxonomy_id"],
            "version": taxonomy["version"],
            "taxonomy_sha256": content_digest(canonical_json_bytes(taxonomy)),
        },
        "facet_id": facet_id,
        "value": value,
        "state": "proposed",
        "origin": "rule",
        "confidence": 0.9,
        "created_at": _created_at(sequence),
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "evidence": [{"evidence_type": "rule", "reference": "synthetic-v2-family-test"}],
        "review": None,
    }
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    return assignment


def _object(port: ExactCommitFamilyPort, value: dict) -> str:
    raw = canonical_json_bytes(value)
    digest = content_digest(raw)
    port.files[
        f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"
    ] = raw
    return digest


def _v2_port(count: int = 130) -> ExactCommitFamilyPort:
    port = ExactCommitFamilyPort()
    taxonomy = _taxonomy()
    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_digest = content_digest(taxonomy_raw)
    port.files[TAXONOMY_PATH] = taxonomy_raw

    knowledge_records = [_knowledge(index) for index in range(count)]
    interaction_records = [_interaction(index) for index in range(count)]
    artifact_records = [_artifact(index) for index in range(count)]

    knowledge_digests = [_object(port, item) for item in knowledge_records]
    interaction_digests = [_object(port, item) for item in interaction_records]
    artifact_digests = [_object(port, item) for item in artifact_records]

    last_knowledge = knowledge_records[-1]
    last_interaction = interaction_records[-1]
    last_artifact = artifact_records[-1]
    assignments = [
        _assignment(
            taxonomy,
            target_type="node",
            target_id=last_knowledge["source"]["node_id"],
            facet_id="knowledge.topic",
            value="knowledge.topic.one",
            sequence=count + 1,
            content_hash=last_knowledge["source"]["content_hash"],
        ),
        _assignment(
            taxonomy,
            target_type="interaction",
            target_id=last_interaction["interaction_id"],
            facet_id="interaction.topic",
            value="interaction.topic.one",
            sequence=count + 2,
        ),
        _assignment(
            taxonomy,
            target_type="artifact",
            target_id=last_artifact["artifact_id"],
            facet_id="artifact.topic",
            value="artifact.topic.one",
            sequence=count + 3,
            content_hash=last_artifact["payload"]["sha256"],
        ),
    ]
    assignment_digests = [_object(port, item) for item in assignments]

    family_values = {
        "knowledge_records": knowledge_digests,
        "interaction_records": interaction_digests,
        "facet_assignments": assignment_digests,
        "computation_artifacts": artifact_digests,
    }
    catalogue_indexes = {}
    for family in FAMILIES:
        ordered, membership, root_bytes = build_catalogue_indexes(family_values[family])
        root_digest = content_digest(root_bytes)
        root_path = (
            f"memory/v1/catalogue/index-roots/{family}/sha256/"
            f"{root_digest.split(':', 1)[1]}.json"
        )
        port.files[root_path] = root_bytes
        catalogue_indexes[family] = {
            "path": root_path,
            "sha256": root_digest,
            "count": len(family_values[family]),
        }
        for tree in (ordered, membership):
            for node_digest, node_bytes in tree.nodes.items():
                port.files[
                    INDEX_NODE_PATH_PREFIX + node_digest.split(":", 1)[1] + ".json"
                ] = node_bytes

    port.files[CATALOGUE_PATH] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": count * 3 + len(assignments),
        "branch": BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": taxonomy["taxonomy_id"],
            "version": taxonomy["version"],
            "path": TAXONOMY_PATH,
            "sha256": taxonomy_digest,
            "status": taxonomy["status"],
        },
        "source_snapshots": [],
        "catalogue_indexes": catalogue_indexes,
        "event_head": None,
        "updated_at": _created_at(count + 4),
    })
    return port



def _replace_v2_family_object(
    port: ExactCommitFamilyPort,
    family: str,
    old_digest: str,
    raw: bytes,
) -> str:
    """Replace one synthetic family reference and rebuild its exact B+ roots."""
    maxima = {
        "knowledge_records": 1000,
        "interaction_records": 1000,
        "facet_assignments": 5000,
        "computation_artifacts": 5000,
    }
    catalogue = __import__("json").loads(port.files[CATALOGUE_PATH])
    reader = MemoryReader(port)
    references = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        family,
        maximum=maxima[family],
    )
    assert old_digest in references
    new_digest = content_digest(raw)
    port.files[
        f"memory/v1/objects/sha256/{new_digest.split(':', 1)[1]}.json"
    ] = raw
    references = [new_digest if item == old_digest else item for item in references]

    ordered, membership, root_bytes = build_catalogue_indexes(references)
    root_digest = content_digest(root_bytes)
    root_path = (
        f"memory/v1/catalogue/index-roots/{family}/sha256/"
        f"{root_digest.split(':', 1)[1]}.json"
    )
    port.files[root_path] = root_bytes
    for tree in (ordered, membership):
        for node_digest, node_bytes in tree.nodes.items():
            port.files[
                INDEX_NODE_PATH_PREFIX + node_digest.split(":", 1)[1] + ".json"
            ] = node_bytes
    catalogue["catalogue_indexes"][family] = {
        "path": root_path,
        "sha256": root_digest,
        "count": len(references),
    }
    port.files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)
    return new_digest


FACET_FILTERS = [
    {"facet_id": "knowledge.topic", "value": "knowledge.topic.one"},
    {"facet_id": "interaction.topic", "value": "interaction.topic.one"},
    {"facet_id": "artifact.topic", "value": "artifact.topic.one"},
]


def test_candidate_v2_session_restore_and_recent_context_use_bounded_family_pages() -> None:
    port = _v2_port(count=130)
    reader = MemoryReader(port)
    page_calls: list[tuple[str, str | None]] = []
    original_read_page = reader.read_catalogue_page

    def tracked_read_page(family: str, *, cursor=None, limit=128, commit_sha=None):
        page_calls.append((family, cursor))
        return original_read_page(
            family,
            cursor=cursor,
            limit=limit,
            commit_sha=commit_sha,
        )

    reader.read_catalogue_page = tracked_read_page
    restored = reader.restore_session("synthetic-session", commit_sha=COMMIT)

    assert restored["memory_commit_sha"] == COMMIT
    assert restored["session_id"] == "synthetic-session"
    assert len(restored["records"]) == 130
    assert [item["sequence"] for item in restored["records"]] == list(range(130))
    assert all(item["entries"] == [] for item in restored["records"])
    interaction_pages = [
        cursor for family, cursor in page_calls
        if family == "interaction_records"
    ]
    assert len(interaction_pages) == 2
    assert interaction_pages[0] is None
    assert interaction_pages[1] is not None

    recent = reader.build_recent_context(
        limit=7,
        include_transcripts=False,
        states=None,
        commit_sha=COMMIT,
    )
    assert recent["memory_commit_sha"] == COMMIT
    assert [item["sequence"] for item in recent["sessions"]] == list(range(123, 130))
    assert all(item["entries"] == [] for item in recent["sessions"])
    interaction_pages = [
        cursor for family, cursor in page_calls
        if family == "interaction_records"
    ]
    assert len(interaction_pages) == 4
    assert {family for family, _cursor in page_calls} == {"interaction_records"}
    assert len({commit_sha for commit_sha, _path in port.calls}) == 1
    assert {commit_sha for commit_sha, _path in port.calls} == {COMMIT}
    assert not hasattr(port, "list_paths")

    # The new high-level context APIs are page-backed; the legacy raw list API
    # must remain V1-only and fail closed for a candidate-v2 snapshot.
    from sfra_memory.reader import MemoryReadError

    with pytest.raises(
        MemoryReadError,
        match="legacy full-list reads are disabled",
    ):
        reader.list_interactions(commit_sha=COMMIT)


def test_candidate_v2_family_queries_page_all_search_families_on_one_exact_commit():
    port = _v2_port()
    reader = MemoryReader(port)

    knowledge = reader.query_knowledge_records(
        [FACET_FILTERS[0]],
        states=("proposed",),
        limit=10,
        commit_sha=COMMIT,
    )
    interactions = reader.query_interactions(
        [FACET_FILTERS[1]],
        states=("proposed",),
        limit=10,
        commit_sha=COMMIT,
    )
    artifacts = reader.query_artifacts(
        required_facets=[FACET_FILTERS[2]],
        states=("proposed",),
        limit=10,
        commit_sha=COMMIT,
    )
    combined = reader.query_memory_records(
        FACET_FILTERS,
        mode="any",
        states=("proposed",),
        families=("knowledge", "interactions", "artifacts"),
        limit=10,
        commit_sha=COMMIT,
    )

    assert knowledge["memory_commit_sha"] == COMMIT
    assert knowledge["total_matches"] == 1
    assert knowledge["results"][0]["record"]["record_id"]
    assert interactions["total_matches"] == 1
    assert interactions["results"][0]["record"]["interaction_id"]
    assert artifacts[0]["record"]["artifact_id"]
    assert len(combined["results"]) == 3
    assert combined["total_matches"] == 3
    assert {item["family"] for item in combined["results"]} == {
        "knowledge", "interactions", "artifacts"
    }
    assert len(reader.list_facet_assignments(commit_sha=COMMIT)) == 3

    # Each searchable family has 130 references, so every result above must
    # cross the 128-entry public page boundary. All I/O stays at one commit.
    assert len({commit_sha for commit_sha, _path in port.calls}) == 1
    assert {commit_sha for commit_sha, _path in port.calls} == {COMMIT}
    assert not hasattr(port, "list_paths")
    assert any(path.startswith(INDEX_NODE_PATH_PREFIX) for _commit, path in port.calls)


def test_candidate_v2_unfiltered_artifact_query_uses_newest_timestamp_window(monkeypatch) -> None:
    port = _v2_port(count=130)
    reader = MemoryReader(port)
    catalogue = json.loads(port.files[CATALOGUE_PATH])
    digests = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "computation_artifacts",
        maximum=5000,
    )

    # Deliberately make the first appended object newest and the final appended
    # object oldest. The unfiltered v2 query must select by timestamp, not B+
    # append order, while keeping only its requested top window in the heap.
    first_record = json.loads(
        port.files[
            f"memory/v1/objects/sha256/{digests[0].split(':', 1)[1]}.json"
        ]
    )
    first_record["created_at"] = "2030-01-01T00:00:00Z"
    first_record["artifact_id"] = logical_record_id(first_record, "artifact_id")
    newest_digest = _replace_v2_family_object(
        port,
        "computation_artifacts",
        digests[0],
        canonical_json_bytes(first_record),
    )

    reader = MemoryReader(port)
    catalogue = json.loads(port.files[CATALOGUE_PATH])
    digests = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "computation_artifacts",
        maximum=5000,
    )
    last_record = json.loads(
        port.files[
            f"memory/v1/objects/sha256/{digests[-1].split(':', 1)[1]}.json"
        ]
    )
    last_record["created_at"] = "2020-01-01T00:00:00Z"
    last_record["artifact_id"] = logical_record_id(last_record, "artifact_id")
    oldest_digest = _replace_v2_family_object(
        port,
        "computation_artifacts",
        digests[-1],
        canonical_json_bytes(last_record),
    )

    reader = MemoryReader(port)
    catalogue = json.loads(port.files[CATALOGUE_PATH])
    current_digests = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "computation_artifacts",
        maximum=5000,
    )
    all_candidates = [
        {
            "object_sha256": digest,
            "record": reader._load_v2_catalogue_object(
                COMMIT,
                digest,
                label="expected v2 artifact",
            ),
        }
        for digest in current_digests
    ]
    expected = sorted(
        all_candidates,
        key=lambda item: (
            reader_module._candidate_created_at(item["record"]),
            item["object_sha256"],
        ),
        reverse=True,
    )[:7]

    page_calls: list[tuple[str, str | None]] = []
    original_read_page = reader.read_catalogue_page

    def tracked_read_page(family: str, *, cursor=None, limit=128, commit_sha=None):
        page_calls.append((family, cursor))
        return original_read_page(
            family,
            cursor=cursor,
            limit=limit,
            commit_sha=commit_sha,
        )

    reader.read_catalogue_page = tracked_read_page

    # Observe the real heap operations used by the unfiltered query. Even with
    # 130 exact-commit artifact references, retained candidate state must never
    # grow beyond the requested seven-item window.
    heap_sizes: list[int] = []
    original_heappush = reader_module.heapq.heappush
    original_heapreplace = reader_module.heapq.heapreplace

    def tracked_heappush(heap, item):
        original_heappush(heap, item)
        heap_sizes.append(len(heap))

    def tracked_heapreplace(heap, item):
        original_heapreplace(heap, item)
        heap_sizes.append(len(heap))

    monkeypatch.setattr(reader_module.heapq, "heappush", tracked_heappush)
    monkeypatch.setattr(reader_module.heapq, "heapreplace", tracked_heapreplace)
    result = reader.query_artifacts(limit=7, commit_sha=COMMIT)

    assert heap_sizes
    assert max(heap_sizes) == 7
    assert len(heap_sizes) > 7
    assert [item["object_sha256"] for item in result] == [
        item["object_sha256"] for item in expected
    ]
    assert result[0]["object_sha256"] == newest_digest
    assert oldest_digest not in {item["object_sha256"] for item in result}
    assert [family for family, _cursor in page_calls] == [
        "computation_artifacts",
        "computation_artifacts",
    ]
    assert len(result) == 7


def test_candidate_v2_family_reader_fails_closed_on_corrupt_object_blob():
    port = _v2_port(count=3)
    # Read the final digest through the public page API, then corrupt only its
    # immutable blob while keeping the exact catalogue and B+ index unchanged.
    page = MemoryReader(port).read_catalogue_page(
        "knowledge_records",
        limit=128,
        commit_sha=COMMIT,
    )
    digest = page["items"][-1]
    object_path = f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"
    port.files[object_path] += b" "

    with pytest.raises(MemoryReadError, match="digest mismatch"):
        MemoryReader(port).query_knowledge_records(
            [FACET_FILTERS[0]],
            states=("proposed",),
            commit_sha=COMMIT,
        )



def test_v2_interaction_transcript_rejects_oversized_record_before_transcript_hydration(monkeypatch):
    port = _v2_port(count=1)
    reader = MemoryReader(port)
    catalogue = __import__("json").loads(port.files[CATALOGUE_PATH])
    old_digest = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "interaction_records",
        maximum=1000,
    )[0]
    object_path = f"memory/v1/objects/sha256/{old_digest.split(':', 1)[1]}.json"
    record = __import__("json").loads(port.files[object_path])
    record["test_padding"] = "x" * (MAX_BLOB_BYTES + 1)
    new_digest = _replace_v2_family_object(
        port,
        "interaction_records",
        old_digest,
        canonical_json_bytes(record),
    )

    reader = MemoryReader(port)
    transcript_hydrations: list[str] = []
    monkeypatch.setattr(
        reader,
        "_load_interaction_entries",
        lambda head, value: transcript_hydrations.append(head),
    )
    with pytest.raises(MemoryReadError, match="oversized"):
        reader.load_interaction_transcript(new_digest, commit_sha=COMMIT)

    assert transcript_hydrations == []
    assert not any(path.startswith("memory/v1/interactions/chunks/") for _sha, path in port.calls)


def test_v2_interaction_transcript_rejects_noncanonical_record_before_transcript_hydration(monkeypatch):
    port = _v2_port(count=1)
    reader = MemoryReader(port)
    catalogue = __import__("json").loads(port.files[CATALOGUE_PATH])
    old_digest = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "interaction_records",
        maximum=1000,
    )[0]
    object_path = f"memory/v1/objects/sha256/{old_digest.split(':', 1)[1]}.json"
    record_bytes = port.files[object_path]
    new_digest = _replace_v2_family_object(
        port,
        "interaction_records",
        old_digest,
        b" " + record_bytes,
    )

    reader = MemoryReader(port)
    transcript_hydrations: list[str] = []
    monkeypatch.setattr(
        reader,
        "_load_interaction_entries",
        lambda head, value: transcript_hydrations.append(head),
    )
    with pytest.raises(MemoryReadError, match="not canonical JSON"):
        reader.load_interaction_transcript(new_digest, commit_sha=COMMIT)

    assert transcript_hydrations == []
    assert not any(path.startswith("memory/v1/interactions/chunks/") for _sha, path in port.calls)


def test_v2_interaction_transcript_rejects_unsupported_schema_before_transcript_hydration(monkeypatch):
    port = _v2_port(count=1)
    reader = MemoryReader(port)
    catalogue = __import__("json").loads(port.files[CATALOGUE_PATH])
    old_digest = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "interaction_records",
        maximum=1000,
    )[0]
    object_path = f"memory/v1/objects/sha256/{old_digest.split(':', 1)[1]}.json"
    record = __import__("json").loads(port.files[object_path])
    record["schema_version"] = 2
    new_digest = _replace_v2_family_object(
        port,
        "interaction_records",
        old_digest,
        canonical_json_bytes(record),
    )

    reader = MemoryReader(port)
    transcript_hydrations: list[str] = []
    monkeypatch.setattr(
        reader,
        "_load_interaction_entries",
        lambda head, value: transcript_hydrations.append(head),
    )
    with pytest.raises(MemoryReadError, match="unsupported schema version"):
        reader.load_interaction_transcript(new_digest, commit_sha=COMMIT)

    assert transcript_hydrations == []


def test_v2_artifact_payload_rejects_oversized_record_before_payload_hydration(monkeypatch):
    port = _v2_port(count=1)
    reader = MemoryReader(port)
    catalogue = __import__("json").loads(port.files[CATALOGUE_PATH])
    old_digest = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "computation_artifacts",
        maximum=5000,
    )[0]
    object_path = f"memory/v1/objects/sha256/{old_digest.split(':', 1)[1]}.json"
    record = __import__("json").loads(port.files[object_path])
    record["test_padding"] = "x" * (MAX_BLOB_BYTES + 1)
    new_digest = _replace_v2_family_object(
        port,
        "computation_artifacts",
        old_digest,
        canonical_json_bytes(record),
    )

    reader = MemoryReader(port)
    payload_hydrations: list[str] = []
    monkeypatch.setattr(
        reader,
        "_read_payload_manifest_bytes",
        lambda *args, **kwargs: payload_hydrations.append("called"),
    )
    with pytest.raises(MemoryReadError, match="oversized"):
        reader.load_artifact_payload(new_digest, commit_sha=COMMIT)

    assert payload_hydrations == []
    assert not any(path.startswith("memory/v1/artifacts/chunks/") for _sha, path in port.calls)


def test_v2_artifact_payload_rejects_noncanonical_record_before_payload_hydration(monkeypatch):
    port = _v2_port(count=1)
    reader = MemoryReader(port)
    catalogue = __import__("json").loads(port.files[CATALOGUE_PATH])
    old_digest = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "computation_artifacts",
        maximum=5000,
    )[0]
    object_path = f"memory/v1/objects/sha256/{old_digest.split(':', 1)[1]}.json"
    record_bytes = port.files[object_path]
    new_digest = _replace_v2_family_object(
        port,
        "computation_artifacts",
        old_digest,
        b" " + record_bytes,
    )

    reader = MemoryReader(port)
    payload_hydrations: list[str] = []
    monkeypatch.setattr(
        reader,
        "_read_payload_manifest_bytes",
        lambda *args, **kwargs: payload_hydrations.append("called"),
    )
    with pytest.raises(MemoryReadError, match="not canonical JSON"):
        reader.load_artifact_payload(new_digest, commit_sha=COMMIT)

    assert payload_hydrations == []
    assert not any(path.startswith("memory/v1/artifacts/chunks/") for _sha, path in port.calls)


def test_v2_artifact_payload_rejects_unsupported_schema_before_payload_hydration(monkeypatch):
    port = _v2_port(count=1)
    reader = MemoryReader(port)
    catalogue = __import__("json").loads(port.files[CATALOGUE_PATH])
    old_digest = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "computation_artifacts",
        maximum=5000,
    )[0]
    object_path = f"memory/v1/objects/sha256/{old_digest.split(':', 1)[1]}.json"
    record = __import__("json").loads(port.files[object_path])
    record["schema_version"] = 2
    new_digest = _replace_v2_family_object(
        port,
        "computation_artifacts",
        old_digest,
        canonical_json_bytes(record),
    )

    reader = MemoryReader(port)
    payload_hydrations: list[str] = []
    monkeypatch.setattr(
        reader,
        "_read_payload_manifest_bytes",
        lambda *args, **kwargs: payload_hydrations.append("called"),
    )
    with pytest.raises(MemoryReadError, match="schema or logical identity"):
        reader.load_artifact_payload(new_digest, commit_sha=COMMIT)

    assert payload_hydrations == []

@pytest.mark.parametrize("family_query", ("knowledge", "interactions", "artifacts"))
def test_candidate_v2_family_query_pages_facet_assignments_once(
    monkeypatch,
    family_query: str,
) -> None:
    port = _v2_port(count=3)
    reader = MemoryReader(port)
    original_read_page = reader.read_catalogue_page
    assignment_page_calls: list[tuple[str | None, int]] = []

    def track_page(family, *, cursor=None, limit=128, commit_sha=None):
        if family == "facet_assignments":
            assignment_page_calls.append((cursor, limit))
        return original_read_page(
            family,
            cursor=cursor,
            limit=limit,
            commit_sha=commit_sha,
        )

    monkeypatch.setattr(reader, "read_catalogue_page", track_page)

    if family_query == "knowledge":
        reader.query_knowledge_records(
            [FACET_FILTERS[0]],
            states=("proposed",),
            limit=10,
            commit_sha=COMMIT,
        )
    elif family_query == "interactions":
        reader.query_interactions(
            [FACET_FILTERS[1]],
            states=("proposed",),
            limit=10,
            commit_sha=COMMIT,
        )
    else:
        reader.query_artifacts(
            required_facets=[FACET_FILTERS[2]],
            states=("proposed",),
            limit=10,
            commit_sha=COMMIT,
        )

    # Each query first obtains the validated assignment digest sequence, then
    # hydrates those objects from that sequence. It must not page the same B+
    # family a second time inside the assignment validator.
    assert assignment_page_calls == [(None, 128)]

def test_v2_interaction_transcript_rejects_wrong_logical_identity_before_transcript_hydration(monkeypatch):
    port = _v2_port(count=1)
    reader = MemoryReader(port)
    catalogue = __import__("json").loads(port.files[CATALOGUE_PATH])
    old_digest = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "interaction_records",
        maximum=1000,
    )[0]
    object_path = f"memory/v1/objects/sha256/{old_digest.split(':', 1)[1]}.json"
    record = __import__("json").loads(port.files[object_path])
    record["interaction_id"] = "sha256:" + "f" * 64
    new_digest = _replace_v2_family_object(
        port,
        "interaction_records",
        old_digest,
        canonical_json_bytes(record),
    )

    reader = MemoryReader(port)
    transcript_hydrations: list[str] = []
    monkeypatch.setattr(
        reader,
        "_load_interaction_entries",
        lambda head, value: transcript_hydrations.append(head),
    )
    with pytest.raises(MemoryReadError, match="record identity is invalid"):
        reader.load_interaction_transcript(new_digest, commit_sha=COMMIT)

    assert transcript_hydrations == []


def test_v2_artifact_payload_rejects_wrong_logical_identity_before_payload_hydration(monkeypatch):
    port = _v2_port(count=1)
    reader = MemoryReader(port)
    catalogue = __import__("json").loads(port.files[CATALOGUE_PATH])
    old_digest = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "computation_artifacts",
        maximum=5000,
    )[0]
    object_path = f"memory/v1/objects/sha256/{old_digest.split(':', 1)[1]}.json"
    record = __import__("json").loads(port.files[object_path])
    record["artifact_id"] = "sha256:" + "f" * 64
    new_digest = _replace_v2_family_object(
        port,
        "computation_artifacts",
        old_digest,
        canonical_json_bytes(record),
    )

    reader = MemoryReader(port)
    payload_hydrations: list[str] = []
    monkeypatch.setattr(
        reader,
        "_read_payload_manifest_bytes",
        lambda *args, **kwargs: payload_hydrations.append("called"),
    )
    with pytest.raises(MemoryReadError, match="schema or logical identity"):
        reader.load_artifact_payload(new_digest, commit_sha=COMMIT)

    assert payload_hydrations == []


@pytest.mark.parametrize(
    "method_name",
    ("query_knowledge_records", "query_interactions", "query_artifacts"),
)
def test_public_query_apis_reject_untrusted_assignment_context(method_name: str) -> None:
    method = getattr(MemoryReader, method_name)
    with pytest.raises(TypeError, match="unexpected keyword"):
        method(None, _candidate_v2_assignment_items=[])


def test_candidate_v2_combined_query_reuses_one_validated_assignment_stream(monkeypatch):
    port = _v2_port(count=3)
    reader = MemoryReader(port)
    original_read_page = reader.read_catalogue_page
    original_load_object = reader._load_v2_catalogue_object
    original_load_taxonomy = reader._load_current_taxonomy
    assignment_page_calls: list[tuple[str | None, int]] = []
    assignment_object_reads: list[str] = []
    taxonomy_loads: list[str] = []

    def track_page(family, *, cursor=None, limit=128, commit_sha=None):
        if family == "facet_assignments":
            assignment_page_calls.append((cursor, limit))
        return original_read_page(
            family,
            cursor=cursor,
            limit=limit,
            commit_sha=commit_sha,
        )

    def track_object(commit_sha, object_sha256, *, label):
        if label == "v2 facet assignment object":
            assignment_object_reads.append(object_sha256)
        return original_load_object(commit_sha, object_sha256, label=label)

    def track_taxonomy(head, catalogue):
        taxonomy_loads.append(head)
        return original_load_taxonomy(head, catalogue)

    monkeypatch.setattr(reader, "read_catalogue_page", track_page)
    monkeypatch.setattr(reader, "_load_v2_catalogue_object", track_object)
    monkeypatch.setattr(reader, "_load_current_taxonomy", track_taxonomy)

    result = reader.query_memory_records(
        [FACET_FILTERS[0]],
        states=("proposed",),
        families=("knowledge", "interactions", "artifacts"),
        limit=10,
        commit_sha=COMMIT,
    )

    # The combined query pages and hydrates the shared assignment stream once,
    # then reuses those validated objects for every selected family.
    assert assignment_page_calls == [(None, PAGE_SIZE)]
    assert len(assignment_object_reads) == 3
    assert len(set(assignment_object_reads)) == 3
    # The taxonomy object is pinned once and shared across all three families.
    assert taxonomy_loads == [COMMIT]
    assert result["memory_commit_sha"] == COMMIT

@pytest.mark.parametrize(
    "public_query",
    (
        "query_knowledge_records",
        "query_interactions",
        "query_artifacts",
    ),
)
def test_public_candidate_v2_queries_do_not_accept_prevalidated_assignment_context(
    public_query: str,
) -> None:
    reader = MemoryReader(_v2_port(count=1))
    parameters = inspect.signature(getattr(reader, public_query)).parameters

    # A prevalidated stream may only flow through the private snapshot helpers
    # called by query_memory_records(). Public callers must derive and validate
    # assignment pages from their own pinned exact snapshot.
    assert "_candidate_v2_assignment_items" not in parameters

def test_candidate_v2_assignment_rejects_empty_target_type_before_taxonomy(monkeypatch):
    port = _v2_port(count=1)
    reader = MemoryReader(port)
    catalogue = json.loads(port.files[CATALOGUE_PATH])
    assignment_digests = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "facet_assignments",
        maximum=5000,
    )
    old_digest = assignment_digests[0]
    old_path = f"memory/v1/objects/sha256/{old_digest.split(':', 1)[1]}.json"
    assignment = json.loads(port.files[old_path])
    assignment["target"]["target_type"] = ""
    assignment.pop("assignment_id")
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    _replace_v2_family_object(
        port,
        "facet_assignments",
        old_digest,
        canonical_json_bytes(assignment),
    )

    # The malformed target must be rejected by the shape guard before the
    # taxonomy applicability validator is invoked.
    monkeypatch.setattr(
        reader_module,
        "validate_facet_assignment",
        lambda *args, **kwargs: pytest.fail(
            "empty target_type must fail before taxonomy validation"
        ),
    )
    with pytest.raises(MemoryReadError, match="target identity is malformed"):
        MemoryReader(port).query_knowledge_records(
            [FACET_FILTERS[0]],
            states=("proposed",),
            limit=10,
            commit_sha=COMMIT,
        )



def test_candidate_v2_store_append_round_trips_into_reader_facet_query() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.store import MemoryStore
    from test_store import (
        make_candidate_assignment,
        make_v2_fake_port,
        seed_candidate_assignment_environment,
    )

    # The Store starts from an empty synthetic v2 catalogue and writes every
    # immutable object, B+ root/node, EventLedger update and assignment lineage
    # commit. The Reader then consumes only the resulting exact commit.
    port = make_v2_fake_port()
    seed_candidate_assignment_environment(port)

    # The Auditor replays assignments from the canonical initial sfra.core v1
    # draft. Keep the synthetic Reader fixture on that same exact taxonomy
    # snapshot instead of leaving the test helper's active review state in place.
    snapshot = port.snapshots[port.head]
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(snapshot[taxonomy_path])
    taxonomy["status"] = "draft"
    taxonomy["review"] = None
    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_raw)
    snapshot[taxonomy_path] = taxonomy_raw
    catalogue = json.loads(snapshot[CATALOGUE_PATH])
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    catalogue["taxonomy"]["status"] = "draft"
    snapshot[CATALOGUE_PATH] = canonical_json_bytes(catalogue)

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
    expected_payload = (
        b"synthetic candidate-v2 artifact payload "
        + (b"x" * (480 * 1024 + 17))
    )
    appended_artifact = store.append_artifact_payload_v2(
        artifact,
        expected_payload,
        event_id="reader-store-round-trip-artifact",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=artifact["created_at"],
    )
    persisted_artifact = json.loads(
        port.snapshots[appended_artifact.commit_sha][appended_artifact.object_path]
    )
    assert len(persisted_artifact["payload"]["parts"]) == 2

    assignment = make_candidate_assignment(
        created_at="2026-12-09T12:01:00Z",
    )
    assignment["target"].update({
        "target_id": appended_artifact.logical_id,
        "content_hash": persisted_artifact["payload"]["sha256"],
        "source_commit_sha": source_commit,
    })
    assignment["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    assignment["assignment_id"] = logical_record_id(assignment, "assignment_id")
    appended_assignment = store.append_record_v2(
        assignment,
        record_kind="facet_assignment",
        event_id="reader-store-round-trip-assignment",
        actor_type="assistant",
        actor_id="synthetic-test",
        created_at=assignment["created_at"],
        target_type="facet_assignment",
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
    restored_payload = reader.load_artifact_payload(
        appended_artifact.object_sha256,
        commit_sha=appended_assignment.commit_sha,
    )
    assert restored_payload == expected_payload

    # Re-run the public exact-commit Auditor over the same Store snapshot that
    # the Reader queried. This closes the synthetic Store -> Query -> Auditor
    # path without relying on the fake port's moving branch head.
    audited = audit_event_ledger_stream(
        port,
        appended_assignment.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.commit_sha == appended_assignment.commit_sha
    assert audited.event_count == audited.verified_event_count == 2
    assert audited.event_record_file_count == 2
    assert audited.orphan_event_record_count == 0
    assert audited.payload_chunk_file_count == 2
    assert audited.orphan_payload_chunk_file_count == 0
    assert audited.taxonomy_snapshot_file_count == 1
    assert audited.orphan_taxonomy_snapshot_count == 0
    assert audited.facet_assignment_reference_file_count == 1
    assert audited.orphan_facet_assignment_reference_count == 0
    assert audited.catalogue_object_files_verified == 2
    assert audited.audit_report is not None
    assert audited.audit_report["completion_status"] == "complete"
    assert audited.audit_report["snapshot"]["memory_commit_sha"] == appended_assignment.commit_sha

def test_candidate_v2_store_interaction_transcript_round_trips_from_chunks(monkeypatch) -> None:
    from sfra_memory.store import MemoryStore
    from test_store import (
        make_v2_fake_port,
        sample_interaction,
        seed_candidate_assignment_environment,
    )

    port = make_v2_fake_port()
    seed_candidate_assignment_environment(port)
    store = MemoryStore(port)

    # Cross the candidate Store's 240 KiB inline threshold so the writer must
    # externalize the transcript into immutable interaction chunk blobs.
    # Place a four-byte UTF-8 character across the 240 KiB immutable chunk
    # boundary so the compact projector must retain decoder state between parts.
    record = sample_interaction(content="")
    first_entry = dict(record["entries"][0])
    first_entry["entry_id"] = "turn-large"
    first_entry["entry_type"] = "message"
    empty_first = canonical_json_bytes([first_entry])
    content_prefix = empty_first.index(b'"content":"') + len(b'"content":"')
    chunk_bytes = 240 * 1024
    leading_x = chunk_bytes - content_prefix - 2
    first_entry["content"] = ("x" * leading_x) + "💡" + ("y" * 5_000)
    decision_content = "Preserve this compact decision."
    decision_entry = {
        **first_entry,
        "entry_id": "decision-1",
        "entry_type": "decision",
        "content": decision_content,
    }
    tail_entry = {
        **first_entry,
        "entry_id": "turn-tail",
        "entry_type": "message",
        "content": "A final synthetic message.",
    }
    record["entries"] = [first_entry, decision_entry, tail_entry]
    encoded_entries = canonical_json_bytes(record["entries"])
    assert encoded_entries.index("💡".encode("utf-8")) == chunk_bytes - 2
    expected_entries = record["entries"]
    expected_decisions = [{
        "entry_id": "decision-1",
        "content": decision_content,
    }]
    appended = store.append_interaction_record_v2(
        record,
        event_id="reader-store-round-trip-large-interaction",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=record["created_at"],
    )

    snapshot = port.snapshots[appended.commit_sha]
    persisted = json.loads(snapshot[appended.object_path])
    manifest = persisted["transcript_payload"]
    assert persisted["entries"] == []
    assert manifest["parts"]
    assert all(part["path"] in snapshot for part in manifest["parts"])

    restored = MemoryReader(port).load_interaction_transcript(
        appended.object_sha256,
        commit_sha=appended.commit_sha,
    )

    assert restored == expected_entries

    session = MemoryReader(port).restore_session(
        record["session_id"],
        commit_sha=appended.commit_sha,
    )
    assert session["memory_commit_sha"] == appended.commit_sha
    assert len(session["records"]) == 1
    assert session["records"][0]["entries"] == expected_entries
    assert session["records"][0]["decisions"] == expected_decisions

    recent = MemoryReader(port).build_recent_context(
        limit=5,
        include_transcripts=True,
        states=None,
        commit_sha=appended.commit_sha,
    )
    assert recent["memory_commit_sha"] == appended.commit_sha
    assert len(recent["sessions"]) == 1
    assert recent["sessions"][0]["session_id"] == record["session_id"]
    assert recent["sessions"][0]["entries"] == expected_entries
    assert recent["decisions"] == [{
        "session_id": record["session_id"],
        "interaction_ref": appended.object_sha256,
        "entry_id": expected_decisions[0]["entry_id"],
        "decision": expected_decisions[0]["content"],
    }]

    compact_reader = MemoryReader(port)

    def unexpected_full_transcript_load(*_args, **_kwargs):
        raise AssertionError("compact context must not materialize the complete transcript")

    monkeypatch.setattr(
        compact_reader,
        "_load_interaction_entries",
        unexpected_full_transcript_load,
    )
    compact_session = compact_reader.restore_session(
        record["session_id"],
        include_transcript=False,
        commit_sha=appended.commit_sha,
    )
    assert compact_session["records"][0]["entries"] == []
    assert compact_session["records"][0]["decisions"] == expected_decisions

    compact_recent = compact_reader.build_recent_context(
        limit=5,
        include_transcripts=False,
        states=None,
        commit_sha=appended.commit_sha,
    )
    assert compact_recent["memory_commit_sha"] == appended.commit_sha
    assert compact_recent["includes_transcripts"] is False
    assert len(compact_recent["sessions"]) == 1
    assert compact_recent["sessions"][0]["entries"] == []
    assert compact_recent["decisions"] == recent["decisions"]

    assert all(
        len(snapshot[part["path"]]) == part["byte_size"]
        for part in manifest["parts"]
    )


def test_v1_session_and_recent_context_keep_strict_facet_assignment_validation() -> None:
    from test_reader import _facet_reader_port

    port = _facet_reader_port()
    catalogue = json.loads(port.files["memory/v1/catalogue/current.json"])
    missing_digest = catalogue["facet_assignments"][0]
    missing_path = (
        "memory/v1/objects/sha256/"
        f"{missing_digest.split(':', 1)[1]}.json"
    )
    del port.files[missing_path]

    reader = MemoryReader(port)
    with pytest.raises(
        MemoryReadError,
        match="referenced immutable memory object is missing",
    ):
        reader.restore_session("no-v1-session")

    with pytest.raises(
        MemoryReadError,
        match="referenced immutable memory object is missing",
    ):
        reader.build_recent_context(states=None)



@pytest.mark.parametrize("context_api", ["restore_session", "build_recent_context"])
def test_candidate_v2_context_apis_reject_over_limit_interaction_family_before_page_reads(
    context_api,
    monkeypatch,
):
    # The existing contract caps interaction hydration at 1,000 records.
    # A 1,001-record root must fail from its declared count before page traversal
    # or immutable interaction-object hydration begins.
    port = _v2_port(count=1001)
    reader = MemoryReader(port)
    page_calls: list[tuple[str, str | None]] = []

    def tracked_read_page(family, *, cursor=None, limit=128, commit_sha=None):
        page_calls.append((family, cursor))
        raise AssertionError("over-limit context must fail before catalogue page reads")

    monkeypatch.setattr(reader, "read_catalogue_page", tracked_read_page)

    with pytest.raises(
        MemoryReadError,
        match="interaction_records exceeds its bounded object hydration limit",
    ):
        if context_api == "restore_session":
            reader.restore_session("synthetic-session", commit_sha=COMMIT)
        else:
            reader.build_recent_context(
                states=None,
                commit_sha=COMMIT,
            )

    assert page_calls == []

@pytest.mark.parametrize(
    "payload",
    [
        b"{}",
        b"[1]",
        b'[{"entry_id":"one"},]',
        b'[{"entry_id":"one"}]trailing',
        b'[{"entry_id":"one"}',
        b'[{"entry_id":}]',
        b'["not an entry object"]',
        bytes((91, 255, 93)),
        pytest.param(b'[{"value":' + b"9" * 5000 + b'}]', id="integer-conversion-limit"),
    ],
)
def test_compact_interaction_projector_rejects_malformed_json_arrays(payload: bytes) -> None:
    projector = reader_module._JsonArrayObjectProjector(lambda _entry: None)
    split_at = max(1, len(payload) // 2)

    with pytest.raises(MemoryReadError):
        projector.feed(payload[:split_at])
        projector.feed(payload[split_at:])
        projector.finish()


@pytest.mark.parametrize(
    "transcript",
    [
        pytest.param(
            b'[{"content":"visible","content":"shadow","entry_id":"one","entry_type":"decision"}]',
            id="duplicate-object-key",
        ),
        pytest.param(
            b'[{"entry_type":"decision","entry_id":"one","content":"visible"}]',
            id="noncanonical-key-order",
        ),
        pytest.param(
            b'[{"content": "visible","entry_id":"one","entry_type":"decision"}]',
            id="object-whitespace",
        ),
        pytest.param(
            b' [{"content":"visible","entry_id":"one","entry_type":"decision"}]',
            id="leading-array-whitespace",
        ),
        pytest.param(
            b'[ {"content":"visible","entry_id":"one","entry_type":"decision"}]',
            id="array-entry-whitespace",
        ),
        pytest.param(
            b'[{"content":"visible","entry_id":"one","entry_type":"decision"}] ',
            id="trailing-array-whitespace",
        ),
        pytest.param(
            b'[{"content":"x","entry_id":"one","entry_type":"decision","score":NaN}]',
            id="non-finite-number",
        ),
    ],
)
def test_chunked_reader_loaders_reject_noncanonical_transcript_bytes(
    transcript: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full_reader = MemoryReader(_v2_port(count=1))
    monkeypatch.setattr(
        full_reader,
        "_read_payload_manifest_bytes",
        lambda *_args, **_kwargs: transcript,
    )
    with pytest.raises(MemoryReadError, match="canonical JSON entries"):
        full_reader._load_interaction_entries(
            COMMIT,
            {"entries": [], "transcript_payload": {}},
        )

    compact_reader = MemoryReader(_v2_port(count=1))

    def feed_verified_chunk(
        _head,
        _manifest,
        *,
        namespace,
        expected_media_type,
        on_chunk,
    ):
        assert namespace == "interactions"
        assert expected_media_type == "application/vnd.sfra.interaction-entries+json"
        on_chunk(transcript)

    monkeypatch.setattr(
        compact_reader,
        "_verify_payload_manifest_chunks",
        feed_verified_chunk,
    )
    # The compact projector may reject non-canonical bytes at the earliest
    # structural boundary (array whitespace/separators) or at entry canonical
    # comparison (duplicate keys/order/NaN). The contract is fail-closed, not
    # one exact diagnostic string for every malformed encoding.
    with pytest.raises(MemoryReadError):
        compact_reader._load_interaction_decisions(
            COMMIT,
            {"entries": [], "transcript_payload": {}},
        )


def test_full_interaction_loader_maps_deep_json_recursion_to_reader_error(monkeypatch) -> None:
    depth = 10_000
    transcript = (
        b'[{"entry_type":"message","nested":'
        + (b'{"x":' * depth)
        + b"0"
        + (b"}" * depth)
        + b"}]"
    )
    reader = MemoryReader(_v2_port(count=1))
    monkeypatch.setattr(
        reader,
        "_read_payload_manifest_bytes",
        lambda *_args, **_kwargs: transcript,
    )

    with pytest.raises(
        MemoryReadError,
        match="interaction transcript payload is not valid UTF-8 JSON",
    ):
        reader._load_interaction_entries(
            COMMIT,
            {"entries": [], "transcript_payload": {}},
        )


def test_full_interaction_loader_maps_integer_conversion_limit_to_reader_error(monkeypatch) -> None:
    transcript = b'[{"entry_type":"message","value":' + b"9" * 5000 + b"}]"
    reader = MemoryReader(_v2_port(count=1))
    monkeypatch.setattr(
        reader,
        "_read_payload_manifest_bytes",
        lambda *_args, **_kwargs: transcript,
    )

    with pytest.raises(
        MemoryReadError,
        match="interaction transcript payload is not valid UTF-8 JSON",
    ):
        reader._load_interaction_entries(
            COMMIT,
            {"entries": [], "transcript_payload": {}},
        )


def test_compact_interaction_projector_maps_deep_json_recursion_to_reader_error() -> None:
    depth = 10_000
    transcript = (
        b'[{"entry_type":"message","nested":'
        + (b'{"x":' * depth)
        + b"0"
        + (b"}" * depth)
        + b"}]"
    )
    observed: list[dict] = []
    projector = reader_module._JsonArrayObjectProjector(observed.append)
    split_at = len(transcript) // 2

    with pytest.raises(MemoryReadError, match="supported JSON nesting depth"):
        projector.feed(transcript[:split_at])
        projector.feed(transcript[split_at:])

    assert observed == []


def test_compact_interaction_projector_preserves_escape_state_across_chunk_boundary() -> None:
    entry = {
        "entry_id": "escaped-reader-entry",
        "entry_type": "decision",
        "content": "braces } ] [ and quote " + chr(34) + " then backslash " + chr(92),
    }
    encoded = canonical_json_bytes([entry])

    # Split immediately after the backslash in a JSON backslash escape.
    escaped_backslash = encoded.index(b"\\\\")
    split_at = escaped_backslash + 1
    assert encoded[split_at - 1 : split_at] == b"\\"
    observed: list[dict] = []
    projector = reader_module._JsonArrayObjectProjector(observed.append)
    projector.feed(encoded[:split_at])
    projector.feed(encoded[split_at:])
    projector.finish()
    assert observed == [entry]

    # The quote escape is a distinct state transition: the backslash is the
    # final byte of one chunk and the escaped quote is the first byte of next.
    escaped_quote = encoded.index(bytes((92, 34)))
    quote_split_at = escaped_quote + 1
    assert encoded[quote_split_at - 1 : quote_split_at] == bytes((92,))
    quote_observed: list[dict] = []
    quote_projector = reader_module._JsonArrayObjectProjector(quote_observed.append)
    quote_projector.feed(encoded[:quote_split_at])
    quote_projector.feed(encoded[quote_split_at:])
    quote_projector.finish()
    assert quote_observed == [entry]


def test_compact_interaction_projector_accepts_empty_and_incrementally_split_arrays() -> None:
    observed: list[dict] = []
    projector = reader_module._JsonArrayObjectProjector(observed.append)

    payload = b'[{"entry_id":"one"},{"content":"ok","entry_id":"two"}]'
    for byte in payload:
        projector.feed(bytes((byte,)))
    projector.finish()

    assert observed == [
        {"entry_id": "one"},
        {"entry_id": "two", "content": "ok"},
    ]

    empty_observed: list[dict] = []
    empty = reader_module._JsonArrayObjectProjector(empty_observed.append)
    empty.feed(b"[]")
    empty.finish()
    assert empty_observed == []



def test_candidate_v2_recent_context_selects_global_newest_across_sessions():
    port = _v2_port(count=4)
    reader = MemoryReader(port)
    catalogue = json.loads(port.files[CATALOGUE_PATH])
    digests = reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "interaction_records",
        maximum=1000,
    )

    # Append/index order and session-name order are both deliberately different
    # from global recency. The final appended record is old; two earlier records
    # from other sessions are the globally newest interactions.
    fixture_changes = (
        (0, "z-old-session", "2026-12-11T00:00:00Z"),
        (1, "a-newest-session", "2026-12-14T00:00:00Z"),
        (2, "b-middle-session", "2026-12-13T00:00:00Z"),
    )
    for index, session_id, created_at in fixture_changes:
        old_digest = digests[index]
        object_path = (
            "memory/v1/objects/sha256/"
            f"{old_digest.split(':', 1)[1]}.json"
        )
        record = json.loads(port.files[object_path])
        record["session_id"] = session_id
        record["created_at"] = created_at
        record["interaction_id"] = logical_record_id(record, "interaction_id")
        _replace_v2_family_object(
            port,
            "interaction_records",
            old_digest,
            canonical_json_bytes(record),
        )

    recent = MemoryReader(port).build_recent_context(
        limit=2,
        include_transcripts=False,
        states=None,
        commit_sha=COMMIT,
    )

    # The bounded window is global by creation time, not the lexical tail of
    # session IDs; output remains chronological within that selected window.
    assert [item["sequence"] for item in recent["sessions"]] == [2, 1]
    assert [item["session_id"] for item in recent["sessions"]] == [
        "b-middle-session",
        "a-newest-session",
    ]



def test_candidate_v2_recent_context_normalizes_offsets_and_breaks_timestamp_ties() -> None:
    port = _v2_port(count=5)
    initial_reader = MemoryReader(port)
    catalogue = json.loads(port.files[CATALOGUE_PATH])
    original_digests = initial_reader._catalogue_family_digests(
        COMMIT,
        catalogue,
        "interaction_records",
        maximum=1000,
    )
    timestamps = {
        0: ("z-session", "2026-12-12T23:00:00+14:00"),
        1: ("a-session", "2026-12-12T09:00:00Z"),
        2: ("z-session", "2026-12-12T09:30:00Z"),
        3: ("a-session", "2026-12-12T10:00:00Z"),
        4: ("z-session", "2026-12-12T08:59:59Z"),
    }
    updated_digests: dict[int, str] = {}
    for digest in original_digests:
        raw = port.files[
            f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"
        ]
        record = json.loads(raw)
        session_id, created_at = timestamps[record["sequence"]]
        record["session_id"] = session_id
        record["created_at"] = created_at
        record["interaction_id"] = logical_record_id(record, "interaction_id")
        updated_digests[record["sequence"]] = _replace_v2_family_object(
            port,
            "interaction_records",
            digest,
            canonical_json_bytes(record),
        )

    latest = MemoryReader(port).build_recent_context(
        limit=2,
        include_transcripts=False,
        states=None,
        commit_sha=COMMIT,
    )

    # 23:00 at +14:00 is 09:00Z, so it must not outrank 10:00Z.
    # A lexicographic sort of the original timestamp strings gets this wrong.
    assert [item["sequence"] for item in latest["sessions"]] == [2, 3]

    full_window = MemoryReader(port).build_recent_context(
        limit=4,
        include_transcripts=False,
        states=None,
        commit_sha=COMMIT,
    )
    # 23:00 at +14:00 and 09:00Z are the same instant. Retain both,
    # and order that tie by immutable object SHA before later timestamps.
    tied_sequences = sorted((0, 1), key=lambda sequence: updated_digests[sequence])
    expected_sequences = tied_sequences + [2, 3]
    assert [item["sequence"] for item in full_window["sessions"]] == expected_sequences
    assert [
        item["interaction_ref"] for item in full_window["sessions"]
    ] == [updated_digests[sequence] for sequence in expected_sequences]


def test_candidate_v3_chunked_interaction_restores_session_and_compact_context(monkeypatch) -> None:
    from sfra_memory.store import MemoryStore
    from sfra_memory.payload_chunk_manifest import (
        PayloadChunkManifestPart,
        build_payload_chunk_manifest_v2,
    )
    from sfra_memory.payload_chunks import SHA256_PREFIX_2_V1, payload_chunk_path
    from test_store import make_v2_fake_port, sample_interaction

    port = make_v2_fake_port()
    port.candidate_v3_write_enabled = True

    # Keep one large non-decision entry ahead of a small decision. The UTF-8
    # code point is deliberately split between immutable V3 payload chunks.
    large_content = ("x" * 300_000) + "💡" + ("y" * 300_000)
    record = sample_interaction(content=large_content)
    record["session_id"] = "v3-reader-context-session"
    record["entries"].append({
        "entry_id": "decision-v3-1",
        "entry_type": "decision",
        "created_at": record["created_at"],
        "speaker_id": "owner",
        "content": "Keep the V3 decision in compact context.",
        "content_format": "plain_text",
    })
    expected_entries = [dict(item) for item in record["entries"]]
    transcript_bytes = canonical_json_bytes(expected_entries)
    emoji_offset = transcript_bytes.index("💡".encode("utf-8"))
    split_at = emoji_offset + 2
    chunks = (
        transcript_bytes[:split_at],
        transcript_bytes[split_at:],
    )
    assert all(chunks)
    assert all(len(chunk) < MAX_BLOB_BYTES for chunk in chunks)

    parts = []
    additional_objects = {}
    for chunk in chunks:
        digest = content_digest(chunk)
        path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
        parts.append(PayloadChunkManifestPart(
            path=path,
            sha256=digest,
            byte_size=len(chunk),
            path_scheme=SHA256_PREFIX_2_V1,
        ))
        additional_objects[path] = chunk
    record["entries"] = []
    record["transcript_payload"] = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type="application/vnd.sfra.interaction-entries+json",
        sha256=content_digest(transcript_bytes),
        byte_size=len(transcript_bytes),
        parts=parts,
        expected_media_type="application/vnd.sfra.interaction-entries+json",
    )

    appended = MemoryStore(port).append_record_v3(
        record,
        record_kind="interaction_record",
        event_id="v3-reader-context-round-trip",
        actor_type="user",
        actor_id="owner",
        created_at=record["created_at"],
        target_type="interaction",
        additional_objects=additional_objects,
    )

    reader = MemoryReader(port)
    restored = reader.restore_session(
        "v3-reader-context-session",
        include_transcript=True,
        commit_sha=appended.commit_sha,
    )
    assert restored["memory_commit_sha"] == appended.commit_sha
    assert len(restored["records"]) == 1
    assert restored["records"][0]["interaction_id"] == appended.logical_id
    assert restored["records"][0]["entries"] == expected_entries
    assert restored["records"][0]["decisions"] == [{
        "entry_id": "decision-v3-1",
        "content": "Keep the V3 decision in compact context.",
    }]

    compact_reader = MemoryReader(port)

    def unexpected_full_transcript_load(*_args, **_kwargs):
        raise AssertionError("compact V3 context must not materialize the full transcript")

    monkeypatch.setattr(
        compact_reader,
        "_load_interaction_entries",
        unexpected_full_transcript_load,
    )
    recent = compact_reader.build_recent_context(
        limit=1,
        include_transcripts=False,
        states=None,
        commit_sha=appended.commit_sha,
    )
    assert recent["memory_commit_sha"] == appended.commit_sha
    assert recent["includes_transcripts"] is False
    assert len(recent["sessions"]) == 1
    assert recent["sessions"][0]["session_id"] == "v3-reader-context-session"
    assert recent["sessions"][0]["entries"] == []
    assert recent["decisions"] == [{
        "session_id": "v3-reader-context-session",
        "interaction_ref": appended.object_sha256,
        "entry_id": "decision-v3-1",
        "decision": "Keep the V3 decision in compact context.",
    }]


@pytest.mark.parametrize(
    "invalid_flag",
    [None, 0, 1, "false", [], {}],
    ids=["none", "zero", "one", "string-false", "list", "mapping"],
)
def test_restore_session_rejects_non_boolean_transcript_flag_before_snapshot(
    invalid_flag: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("invalid transcript flag must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(ValueError, match="include_transcript must be a boolean"):
        reader.restore_session(
            "synthetic-session",
            include_transcript=invalid_flag,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "invalid_flag",
    [None, 0, 1, "false", [], {}],
    ids=["none", "zero", "one", "string-false", "list", "mapping"],
)
def test_build_recent_context_rejects_non_boolean_transcript_flag_before_snapshot(
    invalid_flag: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("invalid transcript flag must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(ValueError, match="include_transcripts must be a boolean"):
        reader.build_recent_context(
            include_transcripts=invalid_flag,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "invalid_states",
    ["open", b"open", 1, {}, ["open", None], [""]],
    ids=["string", "bytes", "integer", "mapping", "non-string-member", "empty-member"],
)
def test_build_recent_context_rejects_malformed_state_filter_before_snapshot(
    invalid_states: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("invalid states filter must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(
        ValueError,
        match="states must be a sequence of non-empty strings or None",
    ):
        reader.build_recent_context(
            states=invalid_states,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "invalid_states",
    ["open", b"open", 1, {}, ["open", None], [""]],
    ids=["string", "bytes", "integer", "mapping", "non-string-member", "empty-member"],
)
def test_list_interactions_rejects_malformed_state_filter_before_snapshot(
    invalid_states: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("invalid states filter must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(
        ValueError,
        match="states must be a sequence of non-empty strings or None",
    ):
        reader.list_interactions(
            states=invalid_states,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "invalid_session_id",
    [1, [], {}, ""],
    ids=["integer", "list", "mapping", "empty-string"],
)
def test_list_interactions_rejects_invalid_session_id_before_snapshot(
    invalid_session_id: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("invalid session_id must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(ValueError, match="session_id must be a non-empty string or None"):
        reader.list_interactions(
            session_id=invalid_session_id,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "invalid_limit",
    [True, False, 0, 1001, "10"],
    ids=["true-is-not-int", "false-is-not-int", "zero", "above-maximum", "string"],
)
def test_list_interactions_rejects_invalid_limit_before_snapshot(
    invalid_limit: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("invalid limit must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(ValueError, match="limit must be between 1 and 1000"):
        reader.list_interactions(
            limit=invalid_limit,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "invalid_limit",
    [True, False, 0, 1001, "10"],
    ids=["true-is-not-int", "false-is-not-int", "zero", "above-maximum", "string"],
)
@pytest.mark.parametrize("query_method", ["knowledge", "interactions"])
def test_facet_query_apis_reject_invalid_limit_before_snapshot(
    invalid_limit: object,
    query_method: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("invalid facet-query limit must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    method = (
        reader.query_knowledge_records
        if query_method == "knowledge"
        else reader.query_interactions
    )
    with pytest.raises(ValueError, match="limit must be between 1 and 1000"):
        method(limit=invalid_limit)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "query_method",
    ["knowledge", "interactions", "artifacts", "combined"],
)
@pytest.mark.parametrize(
    ("argument_name", "invalid_value", "message"),
    [
        pytest.param("required_facets", "facet", "required_facets must be a sequence", id="required-string"),
        pytest.param("required_facets", b"facet", "required_facets must be a sequence", id="required-bytes"),
        pytest.param("required_facets", 1, "required_facets must be a sequence", id="required-integer"),
        pytest.param("required_facets", [None], "required_facets must contain only facet mappings", id="required-bad-member"),
        pytest.param("exclude", "facet", "exclude must be a sequence", id="exclude-string"),
        pytest.param("exclude", {}, "exclude must be a sequence", id="exclude-mapping"),
        pytest.param("exclude", [None], "exclude must contain only facet mappings", id="exclude-bad-member"),
        pytest.param("mode", None, "mode must be 'all' or 'any'", id="mode-none"),
        pytest.param("mode", [], "mode must be 'all' or 'any'", id="mode-list"),
        pytest.param("mode", "invalid", "mode must be 'all' or 'any'", id="mode-unknown"),
        pytest.param("include_descendants", "false", "include_descendants must be a boolean", id="descendants-string"),
        pytest.param("include_descendants", 1, "include_descendants must be a boolean", id="descendants-int"),
        pytest.param("include_descendants", None, "include_descendants must be a boolean", id="descendants-none"),
        pytest.param("states", "confirmed", "states must be a sequence of non-empty strings", id="states-string"),
        pytest.param("states", b"confirmed", "states must be a sequence of non-empty strings", id="states-bytes"),
        pytest.param("states", None, "states must be a sequence of non-empty strings", id="states-none"),
        pytest.param("states", 1, "states must be a sequence of non-empty strings", id="states-int"),
        pytest.param("states", ["confirmed", None], "states must be a sequence of non-empty strings", id="states-bad-member"),
        pytest.param("states", [""], "states must be a sequence of non-empty strings", id="states-empty-member"),
        pytest.param("states", ["unknown"], "states contains an unsupported assignment status", id="states-unknown"),
    ],
)
def test_facet_query_apis_reject_malformed_arguments_before_snapshot(
    query_method: str,
    argument_name: str,
    invalid_value: object,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))
    valid_filter = ({"facet_id": "knowledge.kind", "value": "knowledge.kind.note"},)
    kwargs: dict[str, object] = {
        "required_facets": valid_filter,
        "families": ("knowledge",),
    }
    kwargs[argument_name] = invalid_value

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("malformed facet-query argument must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    if query_method == "knowledge":
        call = lambda: reader.query_knowledge_records(**{
            key: value for key, value in kwargs.items() if key != "families"
        })  # type: ignore[arg-type]
    elif query_method == "interactions":
        call = lambda: reader.query_interactions(**{
            key: value for key, value in kwargs.items() if key != "families"
        })  # type: ignore[arg-type]
    elif query_method == "artifacts":
        call = lambda: reader.query_artifacts(**{
            key: value for key, value in kwargs.items() if key != "families"
        })  # type: ignore[arg-type]
    else:
        call = lambda: reader.query_memory_records(**kwargs)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=message):
        call()


@pytest.mark.parametrize(
    "query_method",
    ["knowledge", "interactions", "artifacts", "combined"],
)
@pytest.mark.parametrize(
    ("argument_name", "invalid_filter"),
    [
        pytest.param("required_facets", {}, id="required-missing-facet-id"),
        pytest.param("required_facets", {"facet_id": ""}, id="required-empty-facet-id"),
        pytest.param("required_facets", {"facet_id": None}, id="required-non-string-facet-id"),
        pytest.param("required_facets", {"facet_id": 1}, id="required-integer-facet-id"),
        pytest.param("exclude", {}, id="exclude-missing-facet-id"),
        pytest.param("exclude", {"facet_id": ""}, id="exclude-empty-facet-id"),
        pytest.param("exclude", {"facet_id": None}, id="exclude-non-string-facet-id"),
        pytest.param("exclude", {"facet_id": 1}, id="exclude-integer-facet-id"),
    ],
)
def test_facet_query_apis_reject_malformed_facet_mapping_before_snapshot(
    query_method: str,
    argument_name: str,
    invalid_filter: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))
    kwargs: dict[str, object] = {
        "required_facets": ({"facet_id": "knowledge.kind", "value": "knowledge.kind.note"},),
        "exclude": (),
        "families": ("knowledge",),
    }
    kwargs[argument_name] = (invalid_filter,)

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("facet mappings without a non-empty facet_id must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    if query_method == "knowledge":
        call = lambda: reader.query_knowledge_records(**{
            key: value for key, value in kwargs.items() if key != "families"
        })  # type: ignore[arg-type]
    elif query_method == "interactions":
        call = lambda: reader.query_interactions(**{
            key: value for key, value in kwargs.items() if key != "families"
        })  # type: ignore[arg-type]
    elif query_method == "artifacts":
        call = lambda: reader.query_artifacts(**{
            key: value for key, value in kwargs.items() if key != "families"
        })  # type: ignore[arg-type]
    else:
        call = lambda: reader.query_memory_records(**kwargs)  # type: ignore[arg-type]

    expected_label = argument_name
    with pytest.raises(
        ValueError,
        match=rf"{expected_label} entries require a non-empty facet_id string",
    ):
        call()


@pytest.mark.parametrize(
    "invalid_limit",
    [True, False, 0, 501, "10"],
    ids=["true-is-not-int", "false-is-not-int", "zero", "above-maximum", "string"],
)
def test_query_artifacts_rejects_invalid_limit_before_snapshot(
    invalid_limit: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("invalid artifact query limit must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(ValueError, match="limit must be an integer between 1 and 500"):
        reader.query_artifacts(limit=invalid_limit)  # type: ignore[arg-type]


@pytest.mark.parametrize("reader_method", ["list_interactions", "build_recent_context"])
@pytest.mark.parametrize(
    "invalid_states",
    [("unknown",), ("open", "unknown")],
    ids=["unknown-only", "mixed-known-and-unknown"],
)
def test_interaction_apis_reject_unsupported_states_before_snapshot(
    reader_method: str,
    invalid_states: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("unsupported interaction state must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(ValueError, match="states contains an unsupported interaction state"):
        if reader_method == "list_interactions":
            reader.list_interactions(states=invalid_states)
        else:
            reader.build_recent_context(states=invalid_states)


@pytest.mark.parametrize(
    ("argument_name", "invalid_value", "message"),
    [
        pytest.param("artifact_kind", "unsupported_kind", "artifact_kind is not a supported computation artifact kind", id="artifact-kind"),
        pytest.param("source_commit_sha", "main", "source_commit_sha must be a lowercase 40-character Git SHA", id="source-commit-sha"),
        pytest.param("snapshot_id", "sha256:" + "a" * 63, "snapshot_id must be sha256:<64 lowercase hex>", id="snapshot-id"),
        pytest.param("node_content_hash", "sha256:" + "G" * 64, "node_content_hash must be sha256:<64 lowercase hex>", id="node-content-hash"),
        pytest.param("interaction_ref", "sha256:invalid", "interaction_ref must be sha256:<64 lowercase hex>", id="interaction-ref"),
        pytest.param("source_repository", "", "source_repository must be a non-empty trimmed string", id="source-repository"),
        pytest.param("source_branch", " main ", "source_branch must be a non-empty trimmed string", id="source-branch"),
        pytest.param("source_scope", 1, "source_scope must be a non-empty trimmed string", id="source-scope"),
        pytest.param("producer_component", [], "producer_component must be a non-empty trimmed string", id="producer-component"),
        pytest.param("producer_version", "v1 ", "producer_version must be a non-empty trimmed string", id="producer_version"),
        pytest.param("node_id", "  ", "node_id must be a non-empty trimmed string", id="node-id"),
        pytest.param("node_role", True, "node_role must be a non-empty trimmed string", id="node-role"),
    ],
)
def test_query_artifacts_rejects_invalid_selectors_before_snapshot(
    argument_name: str,
    invalid_value: object,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("invalid artifact selectors must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(ValueError, match=message):
        reader.query_artifacts(**{argument_name: invalid_value})  # type: ignore[arg-type]


def test_query_artifacts_rejects_descendants_without_facet_filter_before_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("descendant mode without facet filters must fail before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(ValueError, match="include_descendants requires at least one facet filter"):
        reader.query_artifacts(include_descendants=True)


@pytest.mark.parametrize(
    "invalid_limit",
    [True, False, 0, 1001, "10"],
    ids=["true-is-not-int", "false-is-not-int", "zero", "above-maximum", "string"],
)
def test_list_knowledge_records_rejects_invalid_limit_before_snapshot(
    invalid_limit: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("invalid knowledge-record limit must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(ValueError, match="limit must be between 1 and 1000"):
        reader.list_knowledge_records(limit=invalid_limit)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("reader_method", "argument_name"),
    [
        ("load_interaction_transcript", "interaction_sha256"),
        ("load_artifact_payload", "artifact_sha256"),
    ],
)
@pytest.mark.parametrize(
    "invalid_digest",
    ["", None, False, 0, "sha256:" + "G" * 64, "sha256:" + "a" * 63],
    ids=["empty", "none", "false", "zero", "uppercase-hex", "short-digest"],
)
def test_payload_readers_reject_invalid_object_digest_before_snapshot(
    reader_method: str,
    argument_name: str,
    invalid_digest: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("invalid object digest must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    method = getattr(reader, reader_method)
    with pytest.raises(
        MemoryReadError,
        match="object reference is not an exact SHA-256 identity",
    ):
        method(**{argument_name: invalid_digest})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("argument_name", "invalid_value", "message"),
    [
        pytest.param("target_id", [], "target_id must be a non-empty trimmed string or None", id="target-id-list"),
        pytest.param("target_id", "", "target_id must be a non-empty trimmed string or None", id="target-id-empty"),
        pytest.param("target_id", " target ", "target_id must be a non-empty trimmed string or None", id="target-id-untrimmed"),
        pytest.param("states", "confirmed", "states must be a sequence of non-empty strings", id="states-string"),
        pytest.param("states", 1, "states must be a sequence of non-empty strings", id="states-integer"),
        pytest.param("states", ["confirmed", "invalid"], "states contains an unsupported assignment status", id="states-unsupported"),
    ],
)
def test_list_facet_assignments_rejects_malformed_filters_before_snapshot(
    argument_name: str,
    invalid_value: object,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_snapshot(*_args, **_kwargs):
        pytest.fail("malformed assignment filter must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_snapshot", unexpected_snapshot)
    with pytest.raises(ValueError, match=message):
        reader.list_facet_assignments(**{argument_name: invalid_value})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("argument_name", "invalid_value"),
    [
        pytest.param("entity_type", [], id="entity-type-list"),
        pytest.param("namespace", 1, id="namespace-integer"),
        pytest.param("language", {}, id="language-mapping"),
        pytest.param("scope", False, id="scope-bool"),
    ],
)
def test_resolve_entity_rejects_non_string_optional_filters_before_snapshot(
    argument_name: str,
    invalid_value: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_registry_snapshot(*_args, **_kwargs):
        pytest.fail("non-string entity filter must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_entity_registry_snapshot", unexpected_registry_snapshot)
    with pytest.raises(ValueError, match=rf"{argument_name} must be a string or None"):
        reader.resolve_entity("synthetic entity", **{argument_name: invalid_value})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("argument_name", "invalid_value", "message"),
    [
        pytest.param("direction", [], "direction must be both, outgoing or incoming", id="direction-list"),
        pytest.param("direction", None, "direction must be both, outgoing or incoming", id="direction-none"),
        pytest.param("relation_type", [], "relation_type must be a string or None", id="relation-type-list"),
    ],
)
def test_list_entity_relations_rejects_malformed_filters_before_snapshot(
    argument_name: str,
    invalid_value: object,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_registry_snapshot(*_args, **_kwargs):
        pytest.fail("malformed relation filter must be rejected before snapshot reads")

    monkeypatch.setattr(reader, "_entity_registry_snapshot", unexpected_registry_snapshot)
    with pytest.raises(ValueError, match=message):
        reader.list_entity_relations(**{argument_name: invalid_value})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "invalid_entity_id",
    [
        pytest.param("ent:", id="empty-id"),
        pytest.param("ent:" + "a" * 63, id="short-id"),
        pytest.param("ent:" + "A" * 64, id="uppercase-hex"),
        pytest.param("ent:" + "a" * 64 + "x", id="trailing-data"),
    ],
)
def test_resolve_entity_rejects_malformed_stable_ids_before_registry_snapshot(
    invalid_entity_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = MemoryReader(_v2_port(count=1))

    def unexpected_registry_snapshot(*_args, **_kwargs):
        pytest.fail("malformed stable entity IDs must be rejected before registry reads")

    monkeypatch.setattr(reader, "_entity_registry_snapshot", unexpected_registry_snapshot)
    with pytest.raises(ValueError, match="entity identifier must be an exact stable entity ID"):
        reader.resolve_entity(invalid_entity_id)


@pytest.mark.parametrize(
    "invalid_commit_sha",
    ["", False, 0, [], {}],
    ids=["empty-string", "false", "zero", "empty-list", "empty-mapping"],
)
def test_explicit_invalid_commit_sha_never_falls_back_to_branch_head_before_reads(
    invalid_commit_sha: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = ExactCommitFamilyPort()
    branch_head_calls: list[str] = []
    original_branch_head = port.branch_head

    def track_branch_head(branch: str = BRANCH) -> str:
        branch_head_calls.append(branch)
        return original_branch_head(branch)

    monkeypatch.setattr(port, "branch_head", track_branch_head)
    reader = MemoryReader(port)

    with pytest.raises(MemoryReadError, match="memory commit identity is invalid"):
        reader.read_catalogue_page(
            "knowledge_records",
            commit_sha=invalid_commit_sha,  # type: ignore[arg-type]
        )

    assert branch_head_calls == []
    assert port.calls == []


@pytest.mark.parametrize(
    ("family", "maximum"),
    [
        pytest.param("knowledge_records", 1000, id="knowledge"),
        pytest.param("interaction_records", 1000, id="interactions"),
        pytest.param("facet_assignments", 5000, id="facet-assignments"),
        pytest.param("computation_artifacts", 5000, id="artifacts"),
    ],
)
def test_read_catalogue_page_rejects_v2_family_over_bound_before_root_read(
    family: str,
    maximum: int,
) -> None:
    port = _v2_port(count=1)
    catalogue = json.loads(port.files[CATALOGUE_PATH])
    pointer = catalogue["catalogue_indexes"][family]
    pointer["count"] = maximum + 1
    port.files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)
    root_path = pointer["path"]

    # The strict catalogue schema permits a non-negative root count; the
    # public page API must additionally enforce the per-family operational
    # ceiling before it reads or traverses the pointed-to B+ root.
    port.calls.clear()
    with pytest.raises(
        MemoryReadError,
        match=rf"v2 catalogue {family} exceeds its configured family bound",
    ):
        MemoryReader(port).read_catalogue_page(
            family,
            commit_sha=COMMIT,
        )

    assert (COMMIT, root_path) not in port.calls


def test_v2_snapshot_rejects_duplicate_catalogue_keys_before_index_reads() -> None:
    port = _v2_port(count=1)
    canonical_catalogue = port.files[CATALOGUE_PATH]
    # Duplicate a valid field without changing the value json.loads retains.
    # A mapping-only schema check would miss this ambiguous byte representation.
    port.files[CATALOGUE_PATH] = canonical_catalogue[:-1] + b',"schema_version":2}'
    reader = MemoryReader(port)
    port.calls.clear()

    with pytest.raises(MemoryReadError, match="v2 catalogue is not canonical JSON"):
        reader.read_catalogue_page(
            "knowledge_records",
            commit_sha=COMMIT,
        )

    assert port.calls == [(COMMIT, CATALOGUE_PATH)]


@pytest.mark.parametrize(
    "noncanonical_suffix",
    [
        pytest.param(b" ", id="trailing-whitespace"),
        pytest.param(b',"taxonomy_id":"sfra.core"}', id="duplicate-json-key"),
    ],
)
def test_candidate_v2_reader_rejects_noncanonical_taxonomy_bytes(
    noncanonical_suffix: bytes,
) -> None:
    port = _v2_port(count=1)
    catalogue = json.loads(port.files[CATALOGUE_PATH])
    canonical_taxonomy = port.files[TAXONOMY_PATH]
    assert canonical_taxonomy.endswith(b"}")
    if noncanonical_suffix == b" ":
        malformed_taxonomy = canonical_taxonomy + noncanonical_suffix
    else:
        malformed_taxonomy = canonical_taxonomy[:-1] + noncanonical_suffix

    # Keep the catalogue digest binding valid so the failure is specifically
    # the taxonomy's noncanonical byte representation, not a hash mismatch.
    catalogue["taxonomy"]["sha256"] = content_digest(malformed_taxonomy)
    port.files[TAXONOMY_PATH] = malformed_taxonomy
    port.files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)
    port.calls.clear()

    with pytest.raises(
        MemoryReadError,
        match="current v2 facet taxonomy object is not canonical JSON",
    ):
        MemoryReader(port).query_knowledge_records(
            limit=1,
            commit_sha=COMMIT,
        )

    assert port.calls == [
        (COMMIT, CATALOGUE_PATH),
        (COMMIT, TAXONOMY_PATH),
    ]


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
    ],
)
def test_candidate_v2_reader_normalizes_json_parser_bounds(
    raw: bytes,
) -> None:
    port = ExactCommitFamilyPort()
    digest = content_digest(raw)
    path = (
        "memory/v1/objects/sha256/"
        f"{digest.split(':', 1)[1]}.json"
    )
    port.files[path] = raw

    with pytest.raises(
        MemoryReadError,
        match="synthetic v2 object is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        MemoryReader(port)._load_v2_catalogue_object(
            COMMIT,
            digest,
            label="synthetic v2 object",
        )

    assert port.calls == [(COMMIT, path)]


def test_candidate_v2_reader_normalizes_canonical_serialization_recursion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = ExactCommitFamilyPort()
    raw = b'{"value":1}'
    digest = content_digest(raw)
    path = (
        "memory/v1/objects/sha256/"
        f"{digest.split(':', 1)[1]}.json"
    )
    port.files[path] = raw

    def fail_canonicalize(_value):
        raise RecursionError("synthetic canonical serialization depth overflow")

    monkeypatch.setattr(reader_module, "canonical_json_bytes", fail_canonicalize)
    with pytest.raises(
        MemoryReadError,
        match="synthetic v2 object cannot be represented as canonical JSON",
    ):
        MemoryReader(port)._load_v2_catalogue_object(
            COMMIT,
            digest,
            label="synthetic v2 object",
        )

    assert port.calls == [(COMMIT, path)]


@pytest.mark.parametrize(
    "target_format",
    [
        pytest.param("sfra.knowledge-record.v1", id="knowledge-object"),
        pytest.param("sfra.facet-assignment.v1", id="facet-assignment-object"),
    ],
)
def test_candidate_v2_entity_registry_normalizes_record_serialization_recursion(
    target_format: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _v2_port(count=1)
    original_canonicalize = reader_module.canonical_json_bytes

    def fail_record_canonicalize(value):
        if isinstance(value, dict) and value.get("format") == target_format:
            raise RecursionError("synthetic registry object serialization depth overflow")
        return original_canonicalize(value)

    monkeypatch.setattr(
        reader_module,
        "canonical_json_bytes",
        fail_record_canonicalize,
    )
    with pytest.raises(
        MemoryReadError,
        match=rf"{'v2 knowledge object' if target_format == 'sfra.knowledge-record.v1' else 'v2 facet assignment object'} cannot be represented as canonical JSON",
    ):
        MemoryReader(port).resolve_entity("synthetic-missing-entity", commit_sha=COMMIT)

    assert all(commit_sha == COMMIT for commit_sha, _path in port.calls)


@pytest.mark.parametrize(
    ("target", "expected_reads", "message"),
    [
        pytest.param(
            "sfra.memory.event-ledger-head.v2",
            1,
            "EventLedger HEAD cannot be represented as canonical JSON",
            id="event-ledger-head",
        ),
        pytest.param(
            "sfra.memory.event-ledger-root.synthetic",
            2,
            "EventLedger root cannot be represented as canonical JSON",
            id="event-ledger-root",
        ),
    ],
)
def test_candidate_v2_reader_normalizes_event_ledger_descriptor_recursion(
    target: str,
    expected_reads: int,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory.event_ledger import (
        EVENT_LEDGER_HEAD_PATH,
        event_ledger_root_path,
    )

    port = ExactCommitFamilyPort()
    reader = MemoryReader(port)
    reader._snapshot_meta[COMMIT] = ("sfra.memory.catalogue.v2", 1)

    root = {
        "format": "sfra.memory.event-ledger-root.synthetic",
        "event_count": 1,
    }
    root_bytes = canonical_json_bytes(root)
    root_digest = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_digest)
    head = {
        "event_count": 1,
        "event_id_key": "sha256:" + "a" * 64,
        "event_sha256": "sha256:" + "b" * 64,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": None,
        "root_path": root_path,
        "root_sha256": root_digest,
        "schema_version": 2,
        "sequence": 1,
    }
    port.files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(head)
    port.files[root_path] = root_bytes

    original_canonicalize = reader_module.canonical_json_bytes

    def fail_descriptor_canonicalize(value):
        if isinstance(value, dict) and value.get("format") == target:
            raise RecursionError("synthetic EventLedger descriptor serialization overflow")
        return original_canonicalize(value)

    monkeypatch.setattr(
        reader_module,
        "canonical_json_bytes",
        fail_descriptor_canonicalize,
    )
    with pytest.raises(MemoryReadError, match=message):
        reader._load_payload_chunk_index(COMMIT)

    assert len(port.calls) == expected_reads
    assert all(commit_sha == COMMIT for commit_sha, _path in port.calls)
