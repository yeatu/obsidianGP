from __future__ import annotations

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.reader import MemoryReader


BRANCH = "sfra-memory"
COMMIT = "a" * 40
CATALOGUE_PATH = "memory/v1/catalogue/current.json"


class StreamingOnlyPort:
    """Exact-path-only test adapter. Whole-tree reads are forbidden."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.streaming_reads: list[tuple[str, str]] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        raise AssertionError(f"reader used whole-tree read_file() for {path}")

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        assert commit_sha == COMMIT
        self.streaming_reads.append((commit_sha, path))
        return self.files.get(path)


def catalogue() -> bytes:
    return canonical_json_bytes({
        "format": "sfra.memory.catalogue.v1",
        "schema_version": 1,
        "generation": 1,
        "branch": BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "path": "memory/v1/taxonomy/demo-v1.json",
            "sha256": "sha256:" + "0" * 64,
            "status": "draft",
        },
        "source_snapshots": [],
        "knowledge_records": [],
        "interaction_records": [],
        "facet_assignments": [],
        "computation_artifacts": [],
        "event_head": None,
        "updated_at": None,
    })


def test_artifact_object_and_payload_chunks_use_exact_path_reads() -> None:
    payload = b'{"result":"synthetic artifact payload"}'
    chunk_digest = content_digest(payload)
    chunk_path = f"memory/v1/artifacts/chunks/{chunk_digest.split(':', 1)[1]}.bin"
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_id": "synthetic-artifact",
        "payload": {
            "media_type": "application/vnd.sfra.context-pack+json",
            "sha256": chunk_digest,
            "byte_size": len(payload),
            "parts": [{
                "path": chunk_path,
                "sha256": chunk_digest,
                "byte_size": len(payload),
            }],
        },
    }
    artifact_bytes = canonical_json_bytes(artifact)
    artifact_digest = content_digest(artifact_bytes)
    artifact_path = (
        f"memory/v1/objects/sha256/{artifact_digest.split(':', 1)[1]}.json"
    )
    port = StreamingOnlyPort({
        CATALOGUE_PATH: catalogue(),
        artifact_path: artifact_bytes,
        chunk_path: payload,
    })

    restored = MemoryReader(port).load_artifact_payload(
        artifact_digest,
        commit_sha=COMMIT,
    )

    assert restored == payload
    assert [path for _commit, path in port.streaming_reads] == [
        CATALOGUE_PATH,
        artifact_path,
        chunk_path,
    ]


def test_interaction_transcript_chunks_use_exact_path_reads() -> None:
    entries = [{"entry_id": "turn-1", "entry_type": "message", "content": "synthetic"}]
    chunk = canonical_json_bytes(entries)
    digest = content_digest(chunk)
    path = f"memory/v1/interactions/chunks/{digest.split(':', 1)[1]}.bin"
    schema_path = "memory/v1/schemas/interaction-record.schema.json"
    schema = canonical_json_bytes({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["entry_id"],
                    "properties": {
                        "entry_id": {"type": "string", "minLength": 1}
                    },
                },
            }
        },
    })
    port = StreamingOnlyPort({path: chunk, schema_path: schema})
    record = {
        "entries": [],
        "transcript_payload": {
            "media_type": "application/vnd.sfra.interaction-entries+json",
            "sha256": digest,
            "byte_size": len(chunk),
            "parts": [{"path": path, "sha256": digest, "byte_size": len(chunk)}],
        },
    }

    reader = MemoryReader(port)
    reader._remember_snapshot(
        COMMIT,
        {"format": "sfra.memory.catalogue.v1", "generation": 1},
    )
    restored = reader._load_interaction_entries(COMMIT, record)

    assert restored == entries
    assert port.streaming_reads == [
        (COMMIT, schema_path),
        (COMMIT, path),
    ]


def test_taxonomy_snapshot_uses_exact_path_reads() -> None:
    taxonomy = {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "demo",
        "version": 1,
        "status": "draft",
        "facets": [{
            "facet_id": "topic",
            "parent_id": None,
            "label": "Topic",
            "definition": "A synthetic topic facet.",
            "kind": "classification",
            "value_type": "string",
            "values": [],
            "applies_to": ["interaction"],
            "cardinality": "many",
        }],
    }
    raw = canonical_json_bytes(taxonomy)
    digest = content_digest(raw)
    path = "memory/v1/taxonomy/demo-v1.json"
    port = StreamingOnlyPort({path: raw})
    pointer = {
        "taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "path": path,
            "sha256": digest,
        },
    }

    restored = MemoryReader(port)._load_current_taxonomy(COMMIT, pointer)

    assert restored == taxonomy
    assert port.streaming_reads == [(COMMIT, path)]
