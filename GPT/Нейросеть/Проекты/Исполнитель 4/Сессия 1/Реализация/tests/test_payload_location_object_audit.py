from __future__ import annotations

from types import SimpleNamespace

import pytest

from sfra_memory.canonical import content_digest
from sfra_memory.event_ledger import payload_chunk_key
from sfra_memory.payload_chunk_location_objects import build_payload_chunk_location_object
from sfra_memory.payload_location_object_audit import (
    PayloadLocationObjectAuditError,
    audit_payload_location_descriptor_objects,
)
from sfra_memory.payload_chunks import FLAT_SHA256_V1, SHA256_PREFIX_2_V1


COMMIT = "a" * 40


class ReferenceIndex:
    schema_version = 3

    def __init__(self, references):
        self._references = tuple(references)
        self.commit_sha = COMMIT
        self.location_reference_count = len(self._references)

    def iter_location_references(self):
        yield from self._references


class DescriptorPort:
    def __init__(self, files):
        self.files = dict(files)
        self.entries = []
        self.blob_reads = []
        self.path_reads = []

    def iter_file_entries(self, commit_sha, prefix):
        if commit_sha != COMMIT:
            raise AssertionError("descriptor directory scan escaped its pinned commit")
        for path, raw in sorted(self.files.items()):
            if not path.startswith(prefix):
                continue
            entry = SimpleNamespace(
                commit_sha=commit_sha,
                path=path,
                blob_sha="b" * 40,
                size=len(raw),
            )
            self.entries.append(entry)
            yield entry

    def read_blob_entry(self, entry):
        if entry.commit_sha != COMMIT:
            raise AssertionError("descriptor blob read escaped its pinned commit")
        self.blob_reads.append((entry.commit_sha, entry.path))
        return self.files.get(entry.path)

    def read_file_streaming(self, commit_sha, path):
        self.path_reads.append((commit_sha, path))
        return self.files.get(path)


class PathOnlyDescriptorPort:
    def __init__(self, files):
        self.files = dict(files)
        self.path_reads = []

    def iter_paths(self, commit_sha, prefix):
        if commit_sha != COMMIT:
            raise AssertionError("descriptor directory scan escaped its pinned commit")
        for path in sorted(self.files):
            if path.startswith(prefix):
                yield path

    def read_file_streaming(self, commit_sha, path):
        self.path_reads.append((commit_sha, path))
        return self.files.get(path)


def _descriptor(namespace: str, suffix: str, scheme: str = SHA256_PREFIX_2_V1):
    chunk_sha = content_digest(suffix.encode("utf-8"))
    return build_payload_chunk_location_object(namespace, chunk_sha, scheme), chunk_sha


def _index_for(objects_and_chunks):
    references = []
    files = {}
    expected_locations = {}
    for obj, chunk_sha, namespace in objects_and_chunks:
        references.append((payload_chunk_key(namespace, chunk_sha), obj.sha256))
        files[obj.path] = obj.raw
        expected_locations[(namespace, chunk_sha)] = obj.location
    return ReferenceIndex(references), files, expected_locations


def test_descriptor_inventory_resolves_all_references_from_one_exact_blob_directory_pass():
    first, first_chunk = _descriptor("interactions", "synthetic-interaction")
    second, second_chunk = _descriptor("artifacts", "synthetic-artifact", FLAT_SHA256_V1)
    index, files, expected = _index_for([
        (first, first_chunk, "interactions"),
        (second, second_chunk, "artifacts"),
    ])
    port = DescriptorPort(files)

    inventory = audit_payload_location_descriptor_objects(port, COMMIT, index)
    try:
        summary = inventory.summary
        assert summary.commit_sha == COMMIT
        assert summary.descriptor_file_count == 2
        assert summary.referenced_descriptor_count == 2
        assert summary.orphan_descriptor_count == 0
        assert summary.descriptor_bytes_verified == sum(map(len, files.values()))
        assert inventory.resolve("interactions", first_chunk).path == expected[("interactions", first_chunk)].path
        assert inventory.resolve("artifacts", second_chunk).path == expected[("artifacts", second_chunk)].path
        assert len(port.entries) == 2
        assert set(port.blob_reads) == {(COMMIT, path) for path in files}
        assert port.path_reads == []
    finally:
        inventory.close()


def test_descriptor_inventory_detects_unreferenced_blob_without_hydrating_it():
    referenced, chunk_sha = _descriptor("interactions", "referenced-chunk")
    orphan, _orphan_chunk = _descriptor("artifacts", "unreferenced-chunk")
    index, files, _expected = _index_for([
        (referenced, chunk_sha, "interactions"),
    ])
    files[orphan.path] = orphan.raw
    port = DescriptorPort(files)

    with pytest.raises(
        PayloadLocationObjectAuditError,
        match="1 unreferenced descriptor object",
    ):
        audit_payload_location_descriptor_objects(port, COMMIT, index)

    assert (COMMIT, referenced.path) in port.blob_reads
    assert (COMMIT, orphan.path) not in port.blob_reads


def test_descriptor_inventory_fails_when_a_referenced_descriptor_is_missing():
    descriptor, chunk_sha = _descriptor("interactions", "missing-descriptor-chunk")
    index = ReferenceIndex([
        (payload_chunk_key("interactions", chunk_sha), descriptor.sha256),
    ])
    port = DescriptorPort({})

    with pytest.raises(
        PayloadLocationObjectAuditError,
        match="references 1 missing location descriptor object",
    ):
        audit_payload_location_descriptor_objects(port, COMMIT, index)


def test_descriptor_inventory_rejects_descriptor_for_wrong_external_namespace_key():
    descriptor, chunk_sha = _descriptor("artifacts", "wrong-namespace-descriptor")
    index = ReferenceIndex([
        (payload_chunk_key("interactions", chunk_sha), descriptor.sha256),
    ])
    port = DescriptorPort({descriptor.path: descriptor.raw})

    with pytest.raises(
        PayloadLocationObjectAuditError,
        match="does not match its external namespace",
    ):
        audit_payload_location_descriptor_objects(port, COMMIT, index)


def test_descriptor_inventory_rejects_corrupt_referenced_descriptor_bytes():
    descriptor, chunk_sha = _descriptor("interactions", "corrupt-descriptor")
    index = ReferenceIndex([
        (payload_chunk_key("interactions", chunk_sha), descriptor.sha256),
    ])
    port = DescriptorPort({descriptor.path: b'{"format":"corrupt"}'})

    with pytest.raises(
        PayloadLocationObjectAuditError,
        match="missing, oversized or corrupt",
    ):
        audit_payload_location_descriptor_objects(port, COMMIT, index)


def test_descriptor_inventory_enforces_per_shard_bound_before_excess_blob_read(monkeypatch):
    import sfra_memory.payload_location_object_audit as audit_module

    descriptors = []
    first, first_chunk = _descriptor("interactions", "shard-item-1")
    descriptors.append((first, first_chunk, "interactions"))
    target_shard = first.sha256.split(":", 1)[1][:2]
    for number in range(2, 500):
        candidate, chunk_sha = _descriptor("interactions", f"shard-item-{number}")
        if candidate.sha256.split(":", 1)[1][:2] == target_shard:
            descriptors.append((candidate, chunk_sha, "interactions"))
            break
    assert len(descriptors) == 2

    index, files, _expected = _index_for(descriptors)
    port = DescriptorPort(files)
    monkeypatch.setattr(audit_module, "MAX_FILES_PER_PREFIX_SHARD", 1)

    with pytest.raises(
        PayloadLocationObjectAuditError,
        match="prefix shard exceeds",
    ):
        audit_payload_location_descriptor_objects(port, COMMIT, index)

    assert len(port.blob_reads) == 1
    assert port.blob_reads[0][1] == first.path


def test_descriptor_inventory_keeps_exact_commit_path_only_fallback():
    descriptor, chunk_sha = _descriptor("interactions", "legacy-path-only-port")
    index = ReferenceIndex([
        (payload_chunk_key("interactions", chunk_sha), descriptor.sha256),
    ])
    port = PathOnlyDescriptorPort({descriptor.path: descriptor.raw})

    inventory = audit_payload_location_descriptor_objects(port, COMMIT, index)
    try:
        assert inventory.resolve("interactions", chunk_sha).path == descriptor.location.path
        assert port.path_reads == [(COMMIT, descriptor.path)]
    finally:
        inventory.close()


def test_descriptor_inventory_rejects_partial_blob_entry_capability():
    descriptor, chunk_sha = _descriptor("interactions", "partial-blob-capability")
    index = ReferenceIndex([
        (payload_chunk_key("interactions", chunk_sha), descriptor.sha256),
    ])

    class PartialPort:
        def iter_file_entries(self, commit_sha, prefix):
            yield SimpleNamespace(
                commit_sha=COMMIT,
                path=descriptor.path,
                blob_sha="b" * 40,
                size=len(descriptor.raw),
            )

    with pytest.raises(
        PayloadLocationObjectAuditError,
        match="incomplete blob-entry streaming interface",
    ):
        audit_payload_location_descriptor_objects(PartialPort(), COMMIT, index)
