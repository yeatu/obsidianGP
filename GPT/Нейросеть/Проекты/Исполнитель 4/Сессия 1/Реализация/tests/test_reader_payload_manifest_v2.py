from __future__ import annotations

import json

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
ARTIFACT_REF = "sha256:" + "f" * 64
CATALOGUE_PATH = "memory/v1/catalogue/current.json"
INTERACTION_MEDIA = "application/vnd.sfra.interaction-entries+json"


class ExactCommitPort:
    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files = dict(files or {})
        self.calls: list[tuple[str, str]] = []

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        if commit_sha != COMMIT:
            raise AssertionError("Reader escaped its exact commit")
        self.calls.append((commit_sha, path))
        return self.files.get(path)

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file_streaming(commit_sha, path)

    def branch_head(self, _branch: str) -> str:
        return COMMIT


def v2_manifest(
    namespace: str,
    payload: bytes,
    media_type: str,
) -> tuple[dict, dict[str, bytes]]:
    split = max(1, len(payload) // 2)
    chunks = (payload[:split], payload[split:])
    schemes = (FLAT_SHA256_V1, SHA256_PREFIX_2_V1)
    parts: list[PayloadChunkManifestPart] = []
    files: dict[str, bytes] = {}

    for chunk, scheme in zip(chunks, schemes, strict=True):
        assert chunk
        digest = content_digest(chunk)
        path = payload_chunk_path(namespace, digest, scheme)
        files[path] = chunk
        parts.append(
            PayloadChunkManifestPart(
                path=path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=scheme,
            )
        )

    manifest = build_payload_chunk_manifest_v2(
        namespace=namespace,
        media_type=media_type,
        sha256=content_digest(payload),
        byte_size=len(payload),
        parts=parts,
        expected_media_type=media_type,
    )
    return manifest, files


def v1_manifest(namespace: str, payload: bytes, media_type: str) -> tuple[dict, dict[str, bytes]]:
    digest = content_digest(payload)
    path = payload_chunk_path(namespace, digest, FLAT_SHA256_V1)
    return (
        {
            "media_type": media_type,
            "sha256": digest,
            "byte_size": len(payload),
            "parts": [
                {
                    "path": path,
                    "sha256": digest,
                    "byte_size": len(payload),
                }
            ],
        },
        {path: payload},
    )


def add_v1_catalogue(port: ExactCommitPort) -> None:
    port.files[CATALOGUE_PATH] = canonical_json_bytes(
        {
            "branch": "sfra-memory",
            "root": "memory/v1",
            "format": "sfra.memory.catalogue.v1",
            "schema_version": 1,
        }
    )


def test_interaction_reader_hydrates_v2_manifest_with_mixed_flat_and_sharded_parts() -> None:
    entries = [
        {"entry_id": "entry-1", "role": "user", "content": "first"},
        {"entry_id": "entry-2", "role": "assistant", "content": "second"},
    ]
    payload = canonical_json_bytes(entries)
    manifest, files = v2_manifest("interactions", payload, INTERACTION_MEDIA)
    port = ExactCommitPort(files)
    add_v1_catalogue(port)
    reader = MemoryReader(port)

    restored = reader._load_interaction_entries(
        COMMIT,
        {
            "entries": [],
            "transcript_payload": manifest,
        },
    )

    assert restored == entries
    expected_paths = [part["path"] for part in manifest["parts"]]
    assert port.calls == [(COMMIT, CATALOGUE_PATH)] + [
        (COMMIT, path) for path in expected_paths
    ]
    assert any("/interactions/chunks/" in path for path in expected_paths)
    assert any(
        len(path.split("/")) > len(expected_paths[0].split("/"))
        for path in expected_paths
    )


def test_artifact_reader_hydrates_v2_manifest_with_mixed_location_schemes() -> None:
    payload = b"candidate artifact payload split across legacy and prefix-sharded chunks"
    manifest, files = v2_manifest("artifacts", payload, "application/octet-stream")
    port = ExactCommitPort(files)
    add_v1_catalogue(port)
    reader = MemoryReader(port)
    # Isolate payload hydration from object-family loading; the manifest and
    # chunk reads below still pass through the public exact-commit Reader path.
    reader._load_object = lambda _head, _reference: {"payload": manifest}

    restored = reader.load_artifact_payload(ARTIFACT_REF, commit_sha=COMMIT)

    assert restored == payload
    expected_paths = [part["path"] for part in manifest["parts"]]
    assert port.calls == [(COMMIT, CATALOGUE_PATH)] + [
        (COMMIT, path) for path in expected_paths
    ]


def test_artifact_reader_preserves_legacy_v1_flat_manifest_compatibility() -> None:
    payload = b"legacy flat artifact bytes"
    manifest, files = v1_manifest("artifacts", payload, "application/octet-stream")
    port = ExactCommitPort(files)
    add_v1_catalogue(port)
    reader = MemoryReader(port)
    reader._load_object = lambda _head, _reference: {"payload": manifest}

    restored = reader.load_artifact_payload(ARTIFACT_REF, commit_sha=COMMIT)

    assert restored == payload
    assert port.calls == [
        (COMMIT, CATALOGUE_PATH),
        (COMMIT, manifest["parts"][0]["path"]),
    ]


def test_v1_reader_rejects_sharded_path_instead_of_inferencing_a_scheme() -> None:
    payload = b"legacy payload"
    manifest, files = v1_manifest("artifacts", payload, "application/octet-stream")
    flat_path = manifest["parts"][0]["path"]
    digest = manifest["parts"][0]["sha256"]
    sharded_path = payload_chunk_path("artifacts", digest, SHA256_PREFIX_2_V1)
    manifest["parts"][0]["path"] = sharded_path

    port = ExactCommitPort(files)
    add_v1_catalogue(port)
    reader = MemoryReader(port)
    reader._load_object = lambda _head, _reference: {"payload": manifest}

    with pytest.raises(MemoryReadError, match="payload manifest or chunk integrity"):
        reader.load_artifact_payload(ARTIFACT_REF, commit_sha=COMMIT)

    assert port.calls == [(COMMIT, CATALOGUE_PATH)]
    assert flat_path in port.files


def test_reader_rejects_corrupt_sharded_chunk_before_returning_payload() -> None:
    payload = b"chunk integrity must be checked before payload exposure"
    manifest, files = v2_manifest("artifacts", payload, "application/octet-stream")
    first_path = manifest["parts"][0]["path"]
    files[first_path] = b"corrupt-but-present"
    port = ExactCommitPort(files)
    add_v1_catalogue(port)
    reader = MemoryReader(port)
    reader._load_object = lambda _head, _reference: {"payload": manifest}

    with pytest.raises(MemoryReadError, match="payload manifest or chunk integrity"):
        reader.load_artifact_payload(ARTIFACT_REF, commit_sha=COMMIT)

    assert all(commit_sha == COMMIT for commit_sha, _path in port.calls)


def test_interaction_reader_preserves_legacy_v1_flat_manifest_compatibility() -> None:
    entries = [
        {"entry_id": "legacy-1", "role": "user", "content": "legacy transcript"},
        {"entry_id": "legacy-2", "role": "assistant", "content": "still readable"},
    ]
    payload = canonical_json_bytes(entries)
    manifest, files = v1_manifest("interactions", payload, INTERACTION_MEDIA)
    port = ExactCommitPort(files)
    add_v1_catalogue(port)
    reader = MemoryReader(port)

    restored = reader._load_interaction_entries(
        COMMIT,
        {"entries": [], "transcript_payload": manifest},
    )

    assert restored == entries
    assert port.calls == [
        (COMMIT, CATALOGUE_PATH),
        (COMMIT, manifest["parts"][0]["path"]),
    ]


def test_reader_rejects_unknown_v2_path_scheme_before_any_chunk_read() -> None:
    entries = [
        {"entry_id": "scheme-1", "role": "user", "content": "reject unknown schemes"},
        {"entry_id": "scheme-2", "role": "assistant", "content": "before reads"},
    ]
    payload = canonical_json_bytes(entries)
    manifest, files = v2_manifest("interactions", payload, INTERACTION_MEDIA)
    manifest["parts"][0]["path_scheme"] = "sha256-prefix-3-v1"
    port = ExactCommitPort(files)
    reader = MemoryReader(port)

    with pytest.raises(MemoryReadError, match="payload manifest or chunk integrity"):
        reader._load_interaction_entries(
            COMMIT,
            {"entries": [], "transcript_payload": manifest},
        )

    assert port.calls == []


def test_reader_rejects_aggregate_digest_mismatch_after_part_verification() -> None:
    entries = [
        {"entry_id": "digest-1", "role": "user", "content": "part digests are valid"},
        {"entry_id": "digest-2", "role": "assistant", "content": "aggregate is not"},
    ]
    payload = canonical_json_bytes(entries)
    manifest, files = v2_manifest("interactions", payload, INTERACTION_MEDIA)
    manifest["sha256"] = "sha256:" + "9" * 64
    port = ExactCommitPort(files)
    add_v1_catalogue(port)
    reader = MemoryReader(port)

    with pytest.raises(MemoryReadError, match="payload manifest or chunk integrity"):
        reader._load_interaction_entries(
            COMMIT,
            {"entries": [], "transcript_payload": manifest},
        )

    expected_paths = [part["path"] for part in manifest["parts"]]
    assert port.calls == [(COMMIT, CATALOGUE_PATH)] + [
        (COMMIT, path) for path in expected_paths
    ]

def test_interaction_reader_rejects_nonempty_inline_entries_when_manifest_is_present() -> None:
    entries = [{"entry_id": "chunked-1", "role": "assistant", "content": "chunked"}]
    payload = canonical_json_bytes(entries)
    manifest, files = v2_manifest("interactions", payload, INTERACTION_MEDIA)
    port = ExactCommitPort(files)
    reader = MemoryReader(port)

    with pytest.raises(
        MemoryReadError,
        match="chunked interaction also contains inline transcript entries",
    ):
        reader._load_interaction_entries(
            COMMIT,
            {
                "entries": [{"entry_id": "inline-conflict", "role": "user", "content": "other"}],
                "transcript_payload": manifest,
            },
        )

    assert port.calls == []


def test_interaction_reader_treats_missing_inline_entries_as_empty_for_chunked_manifest() -> None:
    entries = [
        {"entry_id": "omitted-1", "role": "user", "content": "missing entries remains compatible"},
        {"entry_id": "omitted-2", "role": "assistant", "content": "manifest is still authoritative"},
    ]
    payload = canonical_json_bytes(entries)
    manifest, _files = v2_manifest("interactions", payload, INTERACTION_MEDIA)
    port = ExactCommitPort(_files)
    add_v1_catalogue(port)
    reader = MemoryReader(port)

    restored = reader._load_interaction_entries(
        COMMIT,
        {"transcript_payload": manifest},
    )

    assert restored == entries
    expected_paths = [part["path"] for part in manifest["parts"]]
    assert port.calls == [(COMMIT, CATALOGUE_PATH)] + [
        (COMMIT, path) for path in expected_paths
    ]

