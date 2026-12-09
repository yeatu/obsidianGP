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
