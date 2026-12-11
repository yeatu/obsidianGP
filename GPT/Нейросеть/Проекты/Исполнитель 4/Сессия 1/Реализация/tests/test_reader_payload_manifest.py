from __future__ import annotations

from typing import Any

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.github_gitdata import MEMORY_BRANCH, MEMORY_ROOT
from sfra_memory.payload_chunk_manifest import PAYLOAD_CHUNK_MANIFEST_V2_FORMAT
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)
from sfra_memory.reader import MemoryReadError, MemoryReader


PINNED_COMMIT = "a" * 40
MOVING_BRANCH_HEAD = "b" * 40
INTERACTION_MEDIA = "application/vnd.sfra.interaction-entries+json"


class ExactCommitReaderPort:
    """Minimal exact-commit read fixture; no live GitHub or memory state."""

    def __init__(self) -> None:
        self.snapshots: dict[str, dict[str, bytes]] = {
            PINNED_COMMIT: {},
            MOVING_BRANCH_HEAD: {},
        }
        self.read_calls: list[tuple[str, str]] = []

    def branch_head(self, _branch: str) -> str:
        return MOVING_BRANCH_HEAD

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        self.read_calls.append((commit_sha, path))
        return self.snapshots.get(commit_sha, {}).get(path)

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file_streaming(commit_sha, path)


def _split_payload(payload: bytes) -> tuple[bytes, bytes]:
    midpoint = max(1, len(payload) // 2)
    return payload[:midpoint], payload[midpoint:]


def _make_manifest(
    namespace: str,
    payload: bytes,
    *,
    version: int,
    schemes: tuple[str, ...] | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    pieces = _split_payload(payload)
    if schemes is None:
        schemes = (FLAT_SHA256_V1, FLAT_SHA256_V1)
    assert len(schemes) == len(pieces)
    media_type = INTERACTION_MEDIA if namespace == "interactions" else "application/octet-stream"
    parts: list[dict[str, Any]] = []
    blobs: dict[str, bytes] = {}

    for piece, scheme in zip(pieces, schemes, strict=True):
        digest = content_digest(piece)
        path = payload_chunk_path(namespace, digest, scheme)
        part: dict[str, Any] = {
            "path": path,
            "sha256": digest,
            "byte_size": len(piece),
        }
        if version == 2:
            part["path_scheme"] = scheme
        parts.append(part)
        blobs[path] = piece

    manifest: dict[str, Any] = {
        "media_type": media_type,
        "sha256": content_digest(payload),
        "byte_size": len(payload),
        "parts": parts,
    }
    if version == 2:
        manifest["format"] = PAYLOAD_CHUNK_MANIFEST_V2_FORMAT
        manifest["schema_version"] = 2
    return manifest, blobs


def _seed_catalogue(port: ExactCommitReaderPort, *, interaction_digests: list[str]) -> None:
    catalogue = {
        "format": "sfra.memory.catalogue.v1",
        "schema_version": 1,
        "branch": MEMORY_BRANCH,
        "root": "memory/v1",
        "interaction_records": interaction_digests,
        "facet_assignments": [],
        "computation_artifacts": [],
        "knowledge_records": [],
    }
    port.snapshots[PINNED_COMMIT][f"{MEMORY_ROOT}catalogue/current.json"] = canonical_json_bytes(catalogue)


def _seed_interaction(
    port: ExactCommitReaderPort,
    entries: list[dict[str, Any]],
    *,
    version: int,
    schemes: tuple[str, ...] | None = None,
) -> tuple[str, dict[str, Any], dict[str, bytes]]:
    payload = canonical_json_bytes(entries)
    manifest, blobs = _make_manifest("interactions", payload, version=version, schemes=schemes)
    record: dict[str, Any] = {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "session_id": "session-reader-manifest",
        "sequence": 1,
        "capture_mode": "full_transcript",
        "created_at": "2026-12-11T00:00:00Z",
        "participants": [{"participant_id": "owner", "role": "user"}],
        "entries": [],
        "transcript_payload": manifest,
        "summary": "Synthetic reader manifest fixture",
        "decisions": [],
        "open_questions": [],
        "intents": [],
        "state": "open",
    }
    record["interaction_id"] = logical_record_id(record, "interaction_id")
    raw = canonical_json_bytes(record)
    object_digest = content_digest(raw)
    object_path = f"{MEMORY_ROOT}objects/sha256/{object_digest.split(':', 1)[1]}.json"
    port.snapshots[PINNED_COMMIT][object_path] = raw
    port.snapshots[PINNED_COMMIT].update(blobs)
    _seed_catalogue(port, interaction_digests=[object_digest])
    return object_digest, record, blobs


def _rewrite_interaction(
    port: ExactCommitReaderPort,
    record: dict[str, Any],
) -> str:
    """Persist a mutated synthetic interaction with a matching logical identity."""
    record["interaction_id"] = logical_record_id(record, "interaction_id")
    raw = canonical_json_bytes(record)
    object_digest = content_digest(raw)
    object_path = f"{MEMORY_ROOT}objects/sha256/{object_digest.split(':', 1)[1]}.json"
    port.snapshots[PINNED_COMMIT][object_path] = raw
    _seed_catalogue(port, interaction_digests=[object_digest])
    return object_digest


def _rewrite_artifact(
    port: ExactCommitReaderPort,
    artifact: dict[str, Any],
) -> str:
    """Persist a mutated synthetic artifact and return its new object digest."""
    raw = canonical_json_bytes(artifact)
    object_digest = content_digest(raw)
    object_path = f"{MEMORY_ROOT}objects/sha256/{object_digest.split(':', 1)[1]}.json"
    port.snapshots[PINNED_COMMIT][object_path] = raw
    return object_digest


def _seed_artifact(
    port: ExactCommitReaderPort,
    payload: bytes,
    *,
    version: int,
    schemes: tuple[str, ...] | None = None,
) -> tuple[str, dict[str, Any], dict[str, bytes]]:
    manifest, blobs = _make_manifest("artifacts", payload, version=version, schemes=schemes)
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": "2026-12-11T00:00:00Z",
        "payload": manifest,
    }
    raw = canonical_json_bytes(artifact)
    object_digest = content_digest(raw)
    object_path = f"{MEMORY_ROOT}objects/sha256/{object_digest.split(':', 1)[1]}.json"
    port.snapshots[PINNED_COMMIT][object_path] = raw
    port.snapshots[PINNED_COMMIT].update(blobs)
    _seed_catalogue(port, interaction_digests=[])
    return object_digest, artifact, blobs


def _sample_entries() -> list[dict[str, Any]]:
    return [
        {
            "entry_id": "reader-message-1",
            "entry_type": "message",
            "created_at": "2026-12-11T00:00:00Z",
            "speaker_id": "owner",
            "content": "A synthetic transcript split across flat and sharded chunks.",
            "content_format": "plain_text",
        },
        {
            "entry_id": "reader-decision-1",
            "entry_type": "decision",
            "created_at": "2026-12-11T00:01:00Z",
            "speaker_id": "assistant",
            "content": "Hydrate only after every chunk and the aggregate digest pass.",
            "content_format": "plain_text",
        },
    ]


def test_restore_session_hydrates_v2_mixed_flat_and_sharded_transcript_at_exact_commit() -> None:
    port = ExactCommitReaderPort()
    entries = _sample_entries()
    _object_digest, _record, blobs = _seed_interaction(
        port,
        entries,
        version=2,
        schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
    )

    restored = MemoryReader(port).restore_session(
        "session-reader-manifest",
        commit_sha=PINNED_COMMIT,
    )

    assert restored["memory_commit_sha"] == PINNED_COMMIT
    assert restored["records"][0]["entries"] == entries
    assert [path for commit, path in port.read_calls if path in blobs] == list(blobs)
    assert all(commit == PINNED_COMMIT for commit, _path in port.read_calls)


def test_restore_session_keeps_legacy_v1_flat_transcript_compatible() -> None:
    port = ExactCommitReaderPort()
    entries = _sample_entries()
    _seed_interaction(port, entries, version=1)

    restored = MemoryReader(port).restore_session(
        "session-reader-manifest",
        commit_sha=PINNED_COMMIT,
    )

    assert restored["records"][0]["entries"] == entries
    chunk_paths = {path for path in port.snapshots[PINNED_COMMIT] if "/interactions/chunks/" in path}
    assert chunk_paths
    assert all("/chunks/sha256/" not in path for path in chunk_paths)


@pytest.mark.parametrize("version", [1, 2])
def test_load_artifact_payload_hydrates_supported_manifest_versions(version: int) -> None:
    port = ExactCommitReaderPort()
    payload = b"A" * 1300 + b"B" * 1400
    schemes = (FLAT_SHA256_V1, SHA256_PREFIX_2_V1) if version == 2 else None
    digest, _artifact, blobs = _seed_artifact(
        port,
        payload,
        version=version,
        schemes=schemes,
    )

    restored = MemoryReader(port).load_artifact_payload(
        digest,
        commit_sha=PINNED_COMMIT,
    )

    assert restored == payload
    assert [path for commit, path in port.read_calls if path in blobs] == list(blobs)
    assert all(commit == PINNED_COMMIT for commit, _path in port.read_calls)


def test_reader_rejects_sharded_path_in_unversioned_v1_before_chunk_read() -> None:
    port = ExactCommitReaderPort()
    entries = _sample_entries()
    _object_digest, record, blobs = _seed_interaction(port, entries, version=1)
    first = record["transcript_payload"]["parts"][0]
    first["path"] = payload_chunk_path("interactions", first["sha256"], SHA256_PREFIX_2_V1)
    _rewrite_interaction(port, record)

    with pytest.raises(MemoryReadError, match="payload manifest or chunk integrity verification failed"):
        MemoryReader(port).restore_session("session-reader-manifest", commit_sha=PINNED_COMMIT)

    assert not any(path in blobs for _commit, path in port.read_calls)


def test_reader_rejects_unknown_v2_scheme_before_chunk_read() -> None:
    port = ExactCommitReaderPort()
    entries = _sample_entries()
    _object_digest, record, blobs = _seed_interaction(
        port,
        entries,
        version=2,
        schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
    )
    record["transcript_payload"]["parts"][1]["path_scheme"] = "sha256-prefix-3-v1"
    _rewrite_interaction(port, record)

    with pytest.raises(MemoryReadError, match="manifest is invalid"):
        MemoryReader(port).restore_session("session-reader-manifest", commit_sha=PINNED_COMMIT)

    assert not any(path in blobs for _commit, path in port.read_calls)


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_reader_rejects_missing_or_corrupt_sharded_artifact_chunk(damage: str) -> None:
    port = ExactCommitReaderPort()
    payload = b"artifact bytes that must not escape before every digest is checked"
    digest, _artifact, blobs = _seed_artifact(
        port,
        payload,
        version=2,
        schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
    )
    sharded_path = next(path for path in blobs if "/chunks/sha256/" in path)
    if damage == "missing":
        del port.snapshots[PINNED_COMMIT][sharded_path]
    else:
        port.snapshots[PINNED_COMMIT][sharded_path] = b"tampered artifact bytes"

    with pytest.raises(MemoryReadError, match="integrity verification failed"):
        MemoryReader(port).load_artifact_payload(digest, commit_sha=PINNED_COMMIT)


def test_reader_rejects_chunked_transcript_with_nonempty_inline_entries() -> None:
    port = ExactCommitReaderPort()
    entries = _sample_entries()
    _object_digest, record, blobs = _seed_interaction(port, entries, version=2)
    record["entries"] = [{"entry_id": "inline-injection"}]
    _rewrite_interaction(port, record)

    with pytest.raises(MemoryReadError, match="inline transcript entries"):
        MemoryReader(port).restore_session("session-reader-manifest", commit_sha=PINNED_COMMIT)

    assert not any(path in blobs for _commit, path in port.read_calls)

def test_restore_session_hydrates_chunked_transcript_when_inline_entries_key_is_absent() -> None:
    port = ExactCommitReaderPort()
    entries = _sample_entries()
    _object_digest, record, _blobs = _seed_interaction(port, entries, version=2)
    del record["entries"]
    _rewrite_interaction(port, record)

    restored = MemoryReader(port).restore_session(
        "session-reader-manifest",
        commit_sha=PINNED_COMMIT,
    )

    assert restored["records"][0]["entries"] == entries


def test_reader_rejects_aggregate_digest_mismatch_after_every_artifact_part_passes() -> None:
    port = ExactCommitReaderPort()
    payload = b"A" * 1300 + b"B" * 1400
    digest, artifact, blobs = _seed_artifact(
        port,
        payload,
        version=2,
        schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
    )
    artifact["payload"]["sha256"] = "sha256:" + "0" * 64
    digest = _rewrite_artifact(port, artifact)

    with pytest.raises(MemoryReadError, match="integrity verification failed"):
        MemoryReader(port).load_artifact_payload(digest, commit_sha=PINNED_COMMIT)

    verified_part_reads = [
        path for commit, path in port.read_calls
        if commit == PINNED_COMMIT and path in blobs
    ]
    assert set(verified_part_reads) == set(blobs)

