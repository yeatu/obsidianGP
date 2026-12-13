from __future__ import annotations

import json

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import (
    build_event_ledger_indexes,
    event_ledger_node_path,
    payload_chunk_key,
)
from sfra_memory.event_ledger_payload_contract import (
    EVENT_LEDGER_V3_FORMAT,
    PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1,
    payload_chunk_root_contract_fields,
)
from sfra_memory.event_ledger_payload_index import (
    EventLedgerPayloadChunkIndex,
    EventLedgerPayloadIndexError,
    payload_chunk_location_object_path,
)
from sfra_memory.github_gitdata import MEMORY_ROOT
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    build_payload_chunk_location_value,
    PAYLOAD_CHUNK_LOCATION_FORMAT,
    parse_payload_chunk_location_value,
    PayloadChunkPathError,
    payload_chunk_path,
)


COMMIT_SHA = "a" * 40


class ExactCommitPort:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.calls: list[tuple[str, str]] = []

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        self.calls.append((commit_sha, path))
        if commit_sha != COMMIT_SHA:
            raise AssertionError("payload index escaped its exact commit")
        return self.files.get(path)

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file_streaming(commit_sha, path)


def _store_v2_nodes(pair) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
        for digest, raw in tree.nodes.items():
            result[event_ledger_node_path(digest)] = raw
    return result


def make_v2_snapshot(namespace: str, digest: str):
    pair, root_bytes = build_event_ledger_indexes(
        [],
        payload_chunks=[(namespace, digest)],
        leaf_capacity=4,
        fanout=4,
    )
    return ExactCommitPort(_store_v2_nodes(pair)), root_bytes


def make_v3_snapshot(entries: list[tuple[str, str, str]]):
    pair, _v2_root = build_event_ledger_indexes(
        [],
        payload_chunks=[],
        leaf_capacity=4,
        fanout=4,
    )
    files: dict[str, bytes] = {}
    descriptor_refs: dict[tuple[str, str], str] = {}

    for namespace, digest, path_scheme in entries:
        location_bytes = build_payload_chunk_location_value(
            namespace,
            digest,
            path_scheme,
        ).encode("utf-8")
        location_ref = content_digest(location_bytes)
        pair.payload_chunks.insert(payload_chunk_key(namespace, digest), location_ref)
        descriptor_refs[(namespace, digest)] = location_ref
        files[payload_chunk_location_object_path(location_ref)] = location_bytes

    root = json.loads(pair.root_descriptor().decode("utf-8"))
    root["format"] = EVENT_LEDGER_V3_FORMAT
    root["schema_version"] = 3
    root["payload_chunk_value"] = PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
    root["payload_chunk_count"] = pair.payload_chunk_count
    root["payload_chunk_root"] = pair.payload_chunks.root.as_json()
    root_bytes = canonical_json_bytes(root)

    for digest, raw in pair.payload_chunks.nodes.items():
        files[event_ledger_node_path(digest)] = raw

    return ExactCommitPort(files), root_bytes, descriptor_refs


def test_v2_digest_only_index_resolves_only_to_legacy_flat_path() -> None:
    namespace = "interactions"
    digest = "sha256:" + "a" * 64
    port, root_bytes = make_v2_snapshot(namespace, digest)

    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
    )
    resolved = index.resolve(namespace, digest)

    assert resolved is not None
    assert resolved.schema_version == 2
    assert resolved.path_scheme == FLAT_SHA256_V1
    assert resolved.path == payload_chunk_path(namespace, digest, FLAT_SHA256_V1)
    assert resolved.location_descriptor_sha256 is None
    assert all(commit == COMMIT_SHA for commit, _path in port.calls)


def test_v2_missing_key_returns_none_without_inventing_a_location() -> None:
    indexed_namespace = "interactions"
    indexed_digest = "sha256:" + "a" * 64
    other_digest = "sha256:" + "b" * 64
    port, root_bytes = make_v2_snapshot(indexed_namespace, indexed_digest)

    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
    )

    assert index.resolve(indexed_namespace, other_digest) is None




def test_root_parser_normalizes_excessive_json_nesting() -> None:
    namespace = "interactions"
    digest = "sha256:" + "5" * 64
    port, root_bytes = make_v2_snapshot(namespace, digest)
    nested = b'{"deep":' + b'[' * 1200 + b'0' + b']' * 1200 + b',' + root_bytes[1:]

    with pytest.raises(EventLedgerPayloadIndexError, match="payload-chunk root cannot be opened"):
        EventLedgerPayloadChunkIndex.from_root_descriptor(port, COMMIT_SHA, nested)

def test_v2_root_with_injected_location_value_marker_fails_closed() -> None:
    namespace = "interactions"
    digest = "sha256:" + "a" * 64
    port, root_bytes = make_v2_snapshot(namespace, digest)
    root = json.loads(root_bytes)
    root["payload_chunk_value"] = PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1

    with pytest.raises(EventLedgerPayloadIndexError, match="digest-only"):
        EventLedgerPayloadChunkIndex.from_root_descriptor(
            port,
            COMMIT_SHA,
            canonical_json_bytes(root),
        )


def test_v3_index_resolves_mixed_flat_and_sharded_location_objects() -> None:
    entries = [
        ("interactions", "sha256:" + "a" * 64, FLAT_SHA256_V1),
        ("interactions", "sha256:" + "b" * 64, SHA256_PREFIX_2_V1),
        ("artifacts", "sha256:" + "c" * 64, SHA256_PREFIX_2_V1),
    ]
    port, root_bytes, refs = make_v3_snapshot(entries)

    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
    )

    for namespace, digest, scheme in entries:
        resolved = index.resolve(namespace, digest)
        assert resolved is not None
        assert resolved.schema_version == 3
        assert resolved.namespace == namespace
        assert resolved.sha256 == digest
        assert resolved.path_scheme == scheme
        assert resolved.path == payload_chunk_path(namespace, digest, scheme)
        assert resolved.location_descriptor_sha256 == refs[(namespace, digest)]

    assert any("/ledger/v2/index-nodes/" in path for _commit, path in port.calls)
    assert all(commit == COMMIT_SHA for commit, _path in port.calls)




def test_v3_empty_payload_index_opens_at_the_exact_commit() -> None:
    port, root_bytes, _refs = make_v3_snapshot([])
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(port, COMMIT_SHA, root_bytes)

    assert index.schema_version == 3
    assert index._payload_chunks.root.count == 0
    assert index.resolve("interactions", "sha256:" + "a" * 64) is None
    assert port.calls
    assert all(commit == COMMIT_SHA for commit, _path in port.calls)


def test_v3_root_rejects_event_index_reference_count_mismatch() -> None:
    namespace = "interactions"
    digest = "sha256:" + "6" * 64
    port, root_bytes, _refs = make_v3_snapshot([(namespace, digest, FLAT_SHA256_V1)])
    root = json.loads(root_bytes)
    root["event_id_index_root"]["count"] += 1

    with pytest.raises(EventLedgerPayloadIndexError, match="event-index root is malformed"):
        EventLedgerPayloadChunkIndex.from_root_descriptor(
            port,
            COMMIT_SHA,
            canonical_json_bytes(root),
        )

def test_v3_missing_key_returns_none() -> None:
    entries = [("interactions", "sha256:" + "a" * 64, SHA256_PREFIX_2_V1)]
    port, root_bytes, _refs = make_v3_snapshot(entries)
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(port, COMMIT_SHA, root_bytes)

    assert index.resolve("interactions", "sha256:" + "b" * 64) is None


def test_v3_descriptor_blob_is_read_at_the_same_exact_commit() -> None:
    namespace = "artifacts"
    digest = "sha256:" + "d" * 64
    port, root_bytes, refs = make_v3_snapshot([(namespace, digest, SHA256_PREFIX_2_V1)])
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(port, COMMIT_SHA, root_bytes)

    resolved = index.resolve(namespace, digest)
    assert resolved is not None
    descriptor_path = payload_chunk_location_object_path(refs[(namespace, digest)])
    assert (COMMIT_SHA, descriptor_path) in port.calls
    assert all(commit == COMMIT_SHA for commit, _path in port.calls)


def test_v3_missing_location_descriptor_fails_closed() -> None:
    namespace = "interactions"
    digest = "sha256:" + "e" * 64
    port, root_bytes, refs = make_v3_snapshot([(namespace, digest, FLAT_SHA256_V1)])
    port.files.pop(payload_chunk_location_object_path(refs[(namespace, digest)]))
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(port, COMMIT_SHA, root_bytes)

    with pytest.raises(EventLedgerPayloadIndexError, match="missing, oversized or corrupt"):
        index.resolve(namespace, digest)


def test_v3_corrupt_location_descriptor_blob_fails_closed() -> None:
    namespace = "interactions"
    digest = "sha256:" + "f" * 64
    port, root_bytes, refs = make_v3_snapshot([(namespace, digest, FLAT_SHA256_V1)])
    path = payload_chunk_location_object_path(refs[(namespace, digest)])
    port.files[path] = b'{"format":"tampered"}'
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(port, COMMIT_SHA, root_bytes)

    with pytest.raises(EventLedgerPayloadIndexError, match="missing, oversized or corrupt"):
        index.resolve(namespace, digest)


def test_v3_descriptor_must_match_the_external_namespace_key() -> None:
    digest = "sha256:" + "1" * 64
    location_bytes = build_payload_chunk_location_value(
        "interactions",
        digest,
        FLAT_SHA256_V1,
    ).encode("utf-8")
    location_ref = content_digest(location_bytes)

    pair, _ = build_event_ledger_indexes(
        [],
        payload_chunks=[],
        leaf_capacity=4,
        fanout=4,
    )
    pair.payload_chunks.insert(payload_chunk_key("artifacts", digest), location_ref)
    root = json.loads(pair.root_descriptor())
    root["format"] = EVENT_LEDGER_V3_FORMAT
    root["schema_version"] = 3
    root["payload_chunk_value"] = PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
    root["payload_chunk_count"] = 1
    root["payload_chunk_root"] = pair.payload_chunks.root.as_json()

    files = {
        payload_chunk_location_object_path(location_ref): location_bytes,
        **{
            event_ledger_node_path(node_sha): raw
            for node_sha, raw in pair.payload_chunks.nodes.items()
        },
    }
    port = ExactCommitPort(files)
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        canonical_json_bytes(root),
    )

    with pytest.raises(EventLedgerPayloadIndexError, match="does not match"):
        index.resolve("artifacts", digest)


def test_v3_root_with_missing_or_wrong_value_marker_fails_closed() -> None:
    namespace = "interactions"
    digest = "sha256:" + "2" * 64
    port, root_bytes, _refs = make_v3_snapshot([(namespace, digest, FLAT_SHA256_V1)])
    root = json.loads(root_bytes)

    for marker in (None, "sha256-digest-v1", "sfra.memory.payload-chunk-location.v1"):
        changed = dict(root)
        if marker is None:
            changed.pop("payload_chunk_value")
        else:
            changed["payload_chunk_value"] = marker
        with pytest.raises(EventLedgerPayloadIndexError):
            EventLedgerPayloadChunkIndex.from_root_descriptor(
                port,
                COMMIT_SHA,
                canonical_json_bytes(changed),
            )


def test_v3_location_descriptor_path_is_derived_from_its_content_digest() -> None:
    namespace = "interactions"
    digest = "sha256:" + "3" * 64
    port, root_bytes, refs = make_v3_snapshot([(namespace, digest, SHA256_PREFIX_2_V1)])
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(port, COMMIT_SHA, root_bytes)
    resolved = index.resolve(namespace, digest)

    assert resolved is not None
    assert resolved.location_descriptor_sha256 == refs[(namespace, digest)]
    assert payload_chunk_location_object_path(resolved.location_descriptor_sha256).startswith(
        f"{MEMORY_ROOT}ledger/v3/payload-chunk-locations/sha256/"
    )


def test_v3_index_reuses_the_existing_immutable_bplus_node_namespace() -> None:
    namespace = "artifacts"
    digest = "sha256:" + "4" * 64
    port, root_bytes, _refs = make_v3_snapshot([(namespace, digest, FLAT_SHA256_V1)])
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(port, COMMIT_SHA, root_bytes)
    index.resolve(namespace, digest)

    read_paths = [path for _commit, path in port.calls]
    assert read_paths
    assert any("/ledger/v2/index-nodes/" in path for path in read_paths)


@pytest.mark.parametrize("codepoint", [0xD800, 0xDFFF])
def test_v3_location_descriptor_parser_normalizes_isolated_surrogates(codepoint: int) -> None:
    digest = "sha256:" + "a" * 64
    with pytest.raises(PayloadChunkPathError, match="UTF-8"):
        parse_payload_chunk_location_value(
            chr(codepoint),
            namespace="interactions",
            digest=digest,
        )


def test_v3_location_descriptor_parser_normalizes_excessive_json_nesting() -> None:
    digest = "sha256:" + "a" * 64
    nested = '{"format":' + "[" * 1200 + "0" + "]" * 1200 + "}"
    with pytest.raises(PayloadChunkPathError, match="unambiguous JSON"):
        parse_payload_chunk_location_value(
            nested,
            namespace="interactions",
            digest=digest,
        )

def test_v3_root_marker_identifies_sha256_reference_not_descriptor_document_format() -> None:
    fields = payload_chunk_root_contract_fields(3)
    location_json = build_payload_chunk_location_value(
        "interactions",
        "sha256:" + "a" * 64,
        FLAT_SHA256_V1,
    )
    location = json.loads(location_json)

    assert fields["payload_chunk_value"] == (
        "sha256-reference-to-sfra.memory.payload-chunk-location.v1"
    )
    assert fields["payload_chunk_value"] == PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
    assert location["format"] == PAYLOAD_CHUNK_LOCATION_FORMAT
    assert location["format"] == "sfra.memory.payload-chunk-location.v1"
    assert fields["payload_chunk_value"] != location["format"]

def test_v3_payload_map_iterates_all_location_references_with_bounded_node_cache() -> None:
    entries = []
    expected = {}
    for number in range(260):
        namespace = "interactions" if number % 2 == 0 else "artifacts"
        digest = content_digest(f"synthetic-v3-chunk:{number}".encode("ascii"))
        scheme = FLAT_SHA256_V1 if number % 3 == 0 else SHA256_PREFIX_2_V1
        entries.append((namespace, digest, scheme))
        location_value = build_payload_chunk_location_value(namespace, digest, scheme)
        expected[payload_chunk_key(namespace, digest)] = content_digest(
            location_value.encode("utf-8")
        )

    port, root_bytes, _descriptor_refs = make_v3_snapshot(entries)
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
    )

    assert index.location_reference_count == len(entries)
    observed = []
    for item in index.iter_location_references():
        # The generator clears lazy B+ nodes before each yielded leaf item.
        assert index._payload_chunks.nodes == {}
        assert index._payload_chunks.refs == {}
        observed.append(item)

    assert dict(observed) == expected
    assert len(observed) == len(entries)
    assert index._payload_chunks.nodes == {}
    assert index._payload_chunks.refs == {}


def test_v2_payload_index_rejects_v3_location_reference_iteration() -> None:
    namespace = "interactions"
    digest = "sha256:" + "d" * 64
    port, root_bytes = make_v2_snapshot(namespace, digest)
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
    )

    with pytest.raises(
        EventLedgerPayloadIndexError,
        match="requires an EventLedger v3 payload map",
    ):
        list(index.iter_location_references())

    with pytest.raises(
        EventLedgerPayloadIndexError,
        match="requires an EventLedger v3 payload map",
    ):
        _ = index.location_reference_count


def test_v3_location_descriptor_parser_normalizes_over_limit_integer_scalars() -> None:
    digest = "sha256:" + "a" * 64
    oversized_integer = '{"format":' + "9" * 5000 + "}"
    with pytest.raises(PayloadChunkPathError, match="unambiguous JSON or exceeds parser bounds"):
        parse_payload_chunk_location_value(
            oversized_integer,
            namespace="interactions",
            digest=digest,
        )
