from __future__ import annotations

from typing import Any

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.payload_chunk_manifest import (
    PayloadChunkManifestPart,
    build_payload_chunk_manifest_v2,
)
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)
from sfra_memory.reader import MemoryReadError, MemoryReader


COMMIT = "a" * 40
ARTIFACT_SHA = "sha256:" + "f" * 64
TRANSCRIPT_MEDIA_TYPE = "application/vnd.sfra.interaction-entries+json"


class ExactCommitReaderPort:
    """Minimal exact-path fake; deliberately exposes no path enumeration."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.reads: list[tuple[str, str]] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        if commit_sha != COMMIT:
            raise AssertionError("Reader attempted a read outside its pinned commit")
        self.reads.append((commit_sha, path))
        return self.files.get(path)


class ArtifactPayloadReader(MemoryReader):
    def __init__(
        self,
        port: ExactCommitReaderPort,
        payload_manifest: dict[str, Any],
    ) -> None:
        super().__init__(port)
        self._payload_manifest = payload_manifest

    def _snapshot(self, commit_sha: str | None = None):
        if commit_sha not in {None, COMMIT}:
            raise AssertionError("unexpected artifact snapshot")
        return COMMIT, {}

    def _load_object(self, head: str, digest: str):
        if head != COMMIT or digest != ARTIFACT_SHA:
            raise AssertionError("artifact object was not read from its exact snapshot")
        return {"payload": self._payload_manifest}


def _part(
    namespace: str,
    chunk: bytes,
    path_scheme: str = FLAT_SHA256_V1,
) -> PayloadChunkManifestPart:
    digest = content_digest(chunk)
    return PayloadChunkManifestPart(
        path=payload_chunk_path(namespace, digest, path_scheme),
        sha256=digest,
        byte_size=len(chunk),
        path_scheme=path_scheme,
    )


def _v1_manifest(
    namespace: str,
    media_type: str,
    chunks: list[bytes],
    payload: bytes,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    files: dict[str, bytes] = {}
    parts: list[dict[str, Any]] = []
    for chunk in chunks:
        part = _part(namespace, chunk)
        parts.append({
            "path": part.path,
            "sha256": part.sha256,
            "byte_size": part.byte_size,
        })
        files[part.path] = chunk
    return (
        {
            "media_type": media_type,
            "sha256": content_digest(payload),
            "byte_size": len(payload),
            "parts": parts,
        },
        files,
    )


def _v2_manifest(
    namespace: str,
    media_type: str,
    chunks: list[tuple[bytes, str]],
    payload: bytes,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    files: dict[str, bytes] = {}
    parts: list[PayloadChunkManifestPart] = []
    for chunk, path_scheme in chunks:
        part = _part(namespace, chunk, path_scheme)
        parts.append(part)
        files[part.path] = chunk
    manifest = build_payload_chunk_manifest_v2(
        namespace=namespace,
        media_type=media_type,
        sha256=content_digest(payload),
        byte_size=len(payload),
        parts=parts,
        expected_media_type=(
            TRANSCRIPT_MEDIA_TYPE if namespace == "interactions" else None
        ),
    )
    return manifest, files


def _entries() -> list[dict[str, str]]:
    return [
        {
            "entry_id": "turn-1",
            "entry_type": "message",
            "content": "First synthetic turn.",
        },
        {
            "entry_id": "turn-2",
            "entry_type": "decision",
            "content": "Preserve the exact memory commit.",
        },
    ]


def test_reader_keeps_legacy_v1_transcript_manifests_on_flat_paths() -> None:
    entries = _entries()
    payload = canonical_json_bytes(entries)
    manifest, files = _v1_manifest(
        "interactions",
        TRANSCRIPT_MEDIA_TYPE,
        [payload],
        payload,
    )
    port = ExactCommitReaderPort(files)
    reader = MemoryReader(port)

    restored = reader._load_interaction_entries(
        COMMIT,
        {"entries": [], "transcript_payload": manifest},
    )

    assert restored == entries
    assert port.reads == [(COMMIT, manifest["parts"][0]["path"])]


def test_reader_hydrates_v2_transcript_with_mixed_flat_and_sharded_parts() -> None:
    entries = _entries()
    payload = canonical_json_bytes(entries)
    boundary = len(payload) // 2
    chunks = [
        (payload[:boundary], FLAT_SHA256_V1),
        (payload[boundary:], SHA256_PREFIX_2_V1),
    ]
    manifest, files = _v2_manifest(
        "interactions",
        TRANSCRIPT_MEDIA_TYPE,
        chunks,
        payload,
    )
    port = ExactCommitReaderPort(files)
    reader = MemoryReader(port)

    restored = reader._load_interaction_entries(
        COMMIT,
        {"entries": [], "transcript_payload": manifest},
    )

    assert restored == entries
    assert [path for _commit, path in port.reads] == [
        part["path"] for part in manifest["parts"]
    ]
    assert {commit for commit, _path in port.reads} == {COMMIT}


def test_reader_loads_v2_artifact_payload_from_sharded_chunks() -> None:
    payload = b"synthetic artifact payload " * 40
    boundary = len(payload) // 3
    chunks = [
        (payload[:boundary], SHA256_PREFIX_2_V1),
        (payload[boundary:2 * boundary], FLAT_SHA256_V1),
        (payload[2 * boundary:], SHA256_PREFIX_2_V1),
    ]
    manifest, files = _v2_manifest(
        "artifacts",
        "application/octet-stream",
        chunks,
        payload,
    )
    port = ExactCommitReaderPort(files)
    reader = ArtifactPayloadReader(port, manifest)

    restored = reader.load_artifact_payload(ARTIFACT_SHA, commit_sha=COMMIT)

    assert restored == payload
    assert [path for _commit, path in port.reads] == [
        part["path"] for part in manifest["parts"]
    ]
    assert {commit for commit, _path in port.reads} == {COMMIT}


def test_reader_rejects_unknown_v2_path_scheme_before_any_blob_read() -> None:
    entries = _entries()
    payload = canonical_json_bytes(entries)
    manifest, files = _v2_manifest(
        "interactions",
        TRANSCRIPT_MEDIA_TYPE,
        [(payload, SHA256_PREFIX_2_V1)],
        payload,
    )
    manifest["parts"][0]["path_scheme"] = "sha256-prefix-3-v1"
    port = ExactCommitReaderPort(files)
    reader = MemoryReader(port)

    with pytest.raises(MemoryReadError, match="manifest failed validation"):
        reader._load_interaction_entries(
            COMMIT,
            {"entries": [], "transcript_payload": manifest},
        )

    assert port.reads == []


def test_reader_rejects_corrupt_chunk_bytes() -> None:
    entries = _entries()
    payload = canonical_json_bytes(entries)
    manifest, files = _v2_manifest(
        "interactions",
        TRANSCRIPT_MEDIA_TYPE,
        [(payload, FLAT_SHA256_V1)],
        payload,
    )
    chunk_path = manifest["parts"][0]["path"]
    files[chunk_path] = payload + b"corruption"
    port = ExactCommitReaderPort(files)
    reader = MemoryReader(port)

    with pytest.raises(MemoryReadError, match="chunk integrity verification failed"):
        reader._load_interaction_entries(
            COMMIT,
            {"entries": [], "transcript_payload": manifest},
        )

    assert port.reads == [(COMMIT, chunk_path)]


def test_reader_rejects_aggregate_digest_mismatch_after_part_verification() -> None:
    entries = _entries()
    payload = canonical_json_bytes(entries)
    manifest, files = _v2_manifest(
        "interactions",
        TRANSCRIPT_MEDIA_TYPE,
        [(payload, FLAT_SHA256_V1)],
        payload,
    )
    manifest["sha256"] = "sha256:" + "9" * 64
    port = ExactCommitReaderPort(files)
    reader = MemoryReader(port)

    with pytest.raises(MemoryReadError, match="aggregate digest and size"):
        reader._load_interaction_entries(
            COMMIT,
            {"entries": [], "transcript_payload": manifest},
        )

    assert len(port.reads) == 1
