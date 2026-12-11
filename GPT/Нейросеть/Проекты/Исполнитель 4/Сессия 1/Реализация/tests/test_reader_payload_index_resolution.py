import json

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    empty_event_ledger_pair_for_commit,
    event_id_key,
    event_ledger_root_path,
)
from sfra_memory.event_ledger_payload_contract import (
    EVENT_LEDGER_V3_FORMAT,
)
from sfra_memory.event_ledger_payload_index import EventLedgerPayloadChunkIndex
from sfra_memory.event_ledger_v3_writer_index import (
    EventLedgerV3IndexWriter,
    PayloadChunkLocationRef,
)
from sfra_memory.payload_chunk_location_objects import build_payload_chunk_location_object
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
CATALOGUE_PATH = "memory/v1/catalogue/current.json"
INTERACTION_MEDIA = "application/vnd.sfra.interaction-entries+json"


def _v1_catalogue_bytes() -> bytes:
    return canonical_json_bytes({
        "format": "sfra.memory.catalogue.v1",
        "schema_version": 1,
        "branch": "sfra-memory",
        "root": "memory/v1",
    })


def _candidate_v2_catalogue_bytes(generation: int = 1) -> bytes:
    digest = "0" * 64
    pointers = {
        family: {
            "path": (
                f"memory/v1/catalogue/index-roots/{family}/sha256/{digest}.json"
            ),
            "sha256": "sha256:" + digest,
            "count": 0,
        }
        for family in (
            "knowledge_records",
            "interaction_records",
            "facet_assignments",
            "computation_artifacts",
        )
    }
    return canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": generation,
        "branch": "sfra-memory",
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": "memory/v1/taxonomy/core-v1.json",
            "sha256": None,
            "status": "draft",
        },
        "source_snapshots": [],
        "catalogue_indexes": pointers,
        "event_head": {
            "sequence": generation,
            "event_id": "candidate-seed",
            "event_sha256": "sha256:" + "1" * 64,
        } if generation else None,
        "updated_at": None,
    })


class ExactCommitPort:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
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


def _chunk_payload(payload: bytes) -> tuple[bytes, ...]:
    split = max(1, len(payload) // 2)
    chunks = (payload[:split], payload[split:])
    return tuple(chunk for chunk in chunks if chunk)


def _candidate_reader(port: ExactCommitPort) -> MemoryReader:
    reader = MemoryReader(port)
    reader._snapshot_meta[COMMIT] = ("sfra.memory.catalogue.v2", 1)
    return reader


def _v3_fixture(
    *,
    manifest_schemes: tuple[str, ...] | None = None,
    index_schemes: tuple[str, ...] | None = None,
    index_chunks: bool = True,
):
    port = ExactCommitPort()
    payload = canonical_json_bytes([
        {"entry_id": "entry-1", "role": "user", "content": "one"},
        {"entry_id": "entry-2", "role": "assistant", "content": "two"},
    ])
    chunks = _chunk_payload(payload)
    default_schemes = (FLAT_SHA256_V1, SHA256_PREFIX_2_V1)
    manifest_schemes = manifest_schemes or default_schemes[: len(chunks)]
    index_schemes = index_schemes or manifest_schemes
    assert len(manifest_schemes) == len(chunks) == len(index_schemes)

    parts = []
    descriptors = []
    refs = []
    for chunk, manifest_scheme, index_scheme in zip(
        chunks, manifest_schemes, index_schemes, strict=True
    ):
        digest = content_digest(chunk)
        manifest_path = payload_chunk_path("interactions", digest, manifest_scheme)
        parts.append(
            PayloadChunkManifestPart(
                path=manifest_path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=manifest_scheme,
            )
        )
        port.files[manifest_path] = chunk
        descriptor = build_payload_chunk_location_object(
            "interactions",
            digest,
            index_scheme,
        )
        descriptors.append(descriptor)
        refs.append(
            PayloadChunkLocationRef(
                namespace="interactions",
                chunk_sha256=digest,
                location_descriptor_sha256=descriptor.sha256,
            )
        )

    manifest = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type=INTERACTION_MEDIA,
        sha256=content_digest(payload),
        byte_size=len(payload),
        parts=parts,
        expected_media_type=INTERACTION_MEDIA,
    )

    writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT)
    event_id = "reader-v3-seed"
    event_sha = content_digest(b"reader-v3-seed")
    writer.append_event(
        event_id,
        event_sha,
        chunk_locations=refs if index_chunks else (),
    )
    root_bytes = writer.root_descriptor()
    port.files.update(writer.pending_updates())
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    port.files[root_path] = root_bytes
    for descriptor in descriptors:
        port.files[descriptor.path] = descriptor.raw
    port.files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "event_count": 1,
        "event_id_key": event_id_key(event_id),
        "event_sha256": event_sha,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": None,
        "root_path": root_path,
        "root_sha256": root_sha,
        "schema_version": 2,
        "sequence": 1,
    })
    return port, manifest, payload, parts


def test_reader_resolves_mixed_flat_and_sharded_v3_locations_at_exact_commit() -> None:
    port, manifest, expected, parts = _v3_fixture()
    reader = _candidate_reader(port)

    restored = reader._read_payload_manifest_bytes(
        COMMIT,
        manifest,
        namespace="interactions",
        expected_media_type=INTERACTION_MEDIA,
    )

    assert restored == expected
    for part in parts:
        assert (COMMIT, part.path) in port.calls
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT,
        port.files[
            json.loads(port.files[EVENT_LEDGER_HEAD_PATH])["root_path"]
        ],
    )
    assert index.schema_version == 3


def test_reader_rejects_manifest_path_that_disagrees_with_v3_location_descriptor() -> None:
    port, manifest, _expected, parts = _v3_fixture(
        manifest_schemes=(FLAT_SHA256_V1, FLAT_SHA256_V1),
        index_schemes=(SHA256_PREFIX_2_V1, FLAT_SHA256_V1),
    )
    reader = _candidate_reader(port)

    with pytest.raises(MemoryReadError, match="manifest location disagrees"):
        reader._read_payload_manifest_bytes(
            COMMIT,
            manifest,
            namespace="interactions",
            expected_media_type=INTERACTION_MEDIA,
        )

    assert (COMMIT, parts[0].path) not in port.calls


def test_reader_rejects_chunk_not_present_in_v3_map_even_when_physical_file_exists() -> None:
    port, manifest, _expected, parts = _v3_fixture(index_chunks=False)
    reader = _candidate_reader(port)

    with pytest.raises(MemoryReadError, match="absent from the exact EventLedger index"):
        reader._read_payload_manifest_bytes(
            COMMIT,
            manifest,
            namespace="interactions",
            expected_media_type=INTERACTION_MEDIA,
        )

    assert all((COMMIT, part.path) not in port.calls for part in parts)


def test_reader_keeps_legacy_v1_manifest_reads_when_no_eventledger_head_exists() -> None:
    port = ExactCommitPort()
    payload = b"legacy flat payload"
    digest = content_digest(payload)
    path = payload_chunk_path("artifacts", digest, FLAT_SHA256_V1)
    manifest = {
        "media_type": "application/octet-stream",
        "sha256": digest,
        "byte_size": len(payload),
        "parts": [{"path": path, "sha256": digest, "byte_size": len(payload)}],
    }
    port.files[path] = payload
    port.files[CATALOGUE_PATH] = _v1_catalogue_bytes()

    restored = MemoryReader(port)._read_payload_manifest_bytes(
        COMMIT,
        manifest,
        namespace="artifacts",
    )

    assert restored == payload
    assert port.calls == [
        (COMMIT, CATALOGUE_PATH),
        (COMMIT, path),
    ]


def test_candidate_v2_snapshot_with_records_fails_closed_when_eventledger_head_is_missing() -> None:
    port = ExactCommitPort()
    payload = b"candidate payload"
    digest = content_digest(payload)
    path = payload_chunk_path("interactions", digest, FLAT_SHA256_V1)
    manifest = {
        "media_type": INTERACTION_MEDIA,
        "sha256": digest,
        "byte_size": len(payload),
        "parts": [{"path": path, "sha256": digest, "byte_size": len(payload)}],
    }
    port.files[path] = payload
    reader = MemoryReader(port)
    reader._snapshot_meta[COMMIT] = ("sfra.memory.catalogue.v2", 1)

    with pytest.raises(MemoryReadError, match="EventLedger HEAD is missing"):
        reader._read_payload_manifest_bytes(
            COMMIT,
            manifest,
            namespace="interactions",
            expected_media_type=INTERACTION_MEDIA,
        )

    assert (COMMIT, path) not in port.calls


def test_reader_resolves_v2_digest_only_map_to_the_legacy_flat_path() -> None:
    port = ExactCommitPort()
    payload = b"v2 indexed flat payload"
    digest = content_digest(payload)
    flat_path = payload_chunk_path("artifacts", digest, FLAT_SHA256_V1)
    port.files[flat_path] = payload
    pair = empty_event_ledger_pair_for_commit(port, COMMIT)
    event_id = "reader-v2-seed"
    event_sha = content_digest(b"reader-v2-seed")
    assert pair.append(event_id, event_sha, chunk_refs=[("artifacts", digest)])
    root_bytes = pair.root_descriptor()
    port.files.update(pair.pending_updates())
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    port.files[root_path] = root_bytes
    port.files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "event_count": 1,
        "event_id_key": event_id_key(event_id),
        "event_sha256": event_sha,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": None,
        "root_path": root_path,
        "root_sha256": root_sha,
        "schema_version": 2,
        "sequence": 1,
    })
    manifest = {
        "media_type": "application/octet-stream",
        "sha256": digest,
        "byte_size": len(payload),
        "parts": [{"path": flat_path, "sha256": digest, "byte_size": len(payload)}],
    }

    restored = _candidate_reader(port)._read_payload_manifest_bytes(
        COMMIT,
        manifest,
        namespace="artifacts",
    )

    assert restored == payload
    assert (COMMIT, flat_path) in port.calls

def test_evicted_v2_snapshot_metadata_is_reclassified_before_legacy_fallback() -> None:
    port = ExactCommitPort()
    port.files[CATALOGUE_PATH] = _candidate_v2_catalogue_bytes(generation=1)
    payload = b"candidate payload must not bypass the EventLedger map"
    digest = content_digest(payload)
    chunk_path = payload_chunk_path("interactions", digest, FLAT_SHA256_V1)
    port.files[chunk_path] = payload
    manifest = {
        "media_type": INTERACTION_MEDIA,
        "sha256": digest,
        "byte_size": len(payload),
        "parts": [{
            "path": chunk_path,
            "sha256": digest,
            "byte_size": len(payload),
        }],
    }
    reader = _candidate_reader(port)

    # Force the original candidate snapshot out of the eight-entry metadata LRU.
    for index in range(1, 10):
        reader._remember_snapshot(
            f"{index:040x}",
            {"format": "sfra.memory.catalogue.v1", "generation": 1},
        )
    assert COMMIT not in reader._snapshot_meta

    with pytest.raises(MemoryReadError, match="EventLedger HEAD is missing"):
        reader._read_payload_manifest_bytes(
            COMMIT,
            manifest,
            namespace="interactions",
            expected_media_type=INTERACTION_MEDIA,
        )

    assert port.calls == [
        (COMMIT, CATALOGUE_PATH),
        (COMMIT, EVENT_LEDGER_HEAD_PATH),
    ]
    assert (COMMIT, chunk_path) not in port.calls

