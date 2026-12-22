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
INTERACTION_MEDIA = "application/vnd.sfra.interaction-entries+json"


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
    catalogue_path = "memory/v1/catalogue/current.json"
    port.files[catalogue_path] = canonical_json_bytes({
        "branch": "sfra-memory",
        "root": "memory/v1",
        "format": "sfra.memory.catalogue.v1",
        "schema_version": 1,
    })

    restored = MemoryReader(port)._read_payload_manifest_bytes(
        COMMIT,
        manifest,
        namespace="artifacts",
    )

    assert restored == payload
    assert port.calls == [(COMMIT, catalogue_path), (COMMIT, path)]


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



def test_network_backed_reader_shares_get_budget_through_eventledger_payload_index():
    delegate, manifest, expected, parts = _v3_fixture()
    root_path = json.loads(delegate.files[EVENT_LEDGER_HEAD_PATH])["root_path"]

    class BudgetedNetworkPayloadPort:
        network_backed = True

        def __init__(self, snapshot_port):
            self.snapshot_port = snapshot_port
            self.api_budget = None
            self.tree_budget = None
            self.reads = []
            self.branch_head_calls = 0

        def branch_head_with_budget(self, branch, *, request_budget):
            self.branch_head_calls += 1
            raise AssertionError("an exact-commit payload read must not resolve the moving branch")

        def read_file_streaming_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert commit_sha == COMMIT
            self.api_budget = request_budget
            self.tree_budget = tree_get_budget
            self.reads.append((path, tree_get_budget, request_budget))
            tree_get_budget.consume()
            return self.snapshot_port.read_file_streaming(commit_sha, path)

    port = BudgetedNetworkPayloadPort(delegate)
    reader = MemoryReader(port, max_api_gets=64)
    reader._snapshot_meta[COMMIT] = ("sfra.memory.catalogue.v2", 1)

    restored = reader._read_payload_manifest_bytes(
        COMMIT,
        manifest,
        namespace="interactions",
        expected_media_type=INTERACTION_MEDIA,
    )

    read_paths = [path for path, _tree, _api in port.reads]
    assert restored == expected
    assert port.branch_head_calls == 0
    assert EVENT_LEDGER_HEAD_PATH in read_paths
    assert root_path in read_paths
    assert any(path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX) for path in read_paths)
    assert all(part.path in read_paths for part in parts)
    assert any(
        path not in {EVENT_LEDGER_HEAD_PATH, root_path}
        and not path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX)
        and path not in {part.path for part in parts}
        for path in read_paths
    ), "V3 location descriptors must use the same bounded Reader port"
    assert port.api_budget is not None
    assert port.tree_budget is not None
    assert port.tree_budget.parent is port.api_budget
    assert port.tree_budget.used == len(port.reads)
    assert port.api_budget.used == port.tree_budget.used
    assert all(
        tree is port.tree_budget and api is port.api_budget
        for _path, tree, api in port.reads
    )


def test_reader_v2_payload_index_reuses_captured_local_reader() -> None:
    delegate = ExactCommitPort()
    payload = b"v2 indexed flat payload through a one-shot local reader"
    digest = content_digest(payload)
    flat_path = payload_chunk_path("artifacts", digest, FLAT_SHA256_V1)
    delegate.files[flat_path] = payload
    pair = empty_event_ledger_pair_for_commit(delegate, COMMIT)
    event_id = "reader-v2-one-shot-local-seed"
    event_sha = content_digest(b"reader-v2-one-shot-local-seed")
    assert pair.append(event_id, event_sha, chunk_refs=[("artifacts", digest)])
    root_bytes = pair.root_descriptor()
    delegate.files.update(pair.pending_updates())
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    delegate.files[root_path] = root_bytes
    delegate.files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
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

    class OneShotLocalPort:
        network_backed = False

        def __init__(self) -> None:
            self.streaming_getter_reads = 0

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            if self.streaming_getter_reads > 1:
                raise AssertionError("local streaming reader descriptor was resolved twice")
            return self._read_file_streaming

        def _read_file_streaming(self, commit_sha: str, path: str):
            return delegate.read_file_streaming(commit_sha, path)

        def read_file(self, commit_sha: str, path: str):
            return delegate.read_file(commit_sha, path)

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = OneShotLocalPort()
    reader = MemoryReader(port)
    reader._snapshot_meta[COMMIT] = ("sfra.memory.catalogue.v2", 1)

    restored = reader._read_payload_manifest_bytes(
        COMMIT,
        manifest,
        namespace="artifacts",
    )

    assert restored == payload
    assert port.streaming_getter_reads == 1
    assert any(
        path.startswith("memory/v1/ledger/v2/index-nodes/")
        for _commit, path in delegate.calls
    )
    assert all(commit_sha == COMMIT for commit_sha, _path in delegate.calls)
