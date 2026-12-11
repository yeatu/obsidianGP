from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Iterator

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.catalogue_index import (
    CatalogueIndexPair,
    INDEX_NODE_PATH_PREFIX,
    build_catalogue_indexes,
)
from sfra_memory.catalogue_object_audit import (
    CATALOGUE_FAMILIES,
    OBJECT_DIRECTORY_PREFIX,
    CatalogueObjectAuditError,
    audit_catalogue_object_files,
)
from sfra_memory.github_gitdata import MEMORY_BRANCH, MEMORY_ROOT


PINNED_COMMIT = "a" * 40
CATALOGUE_PATH = f"{MEMORY_ROOT}catalogue/current.json"


class FixturePort:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.reads: list[tuple[str, str]] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.reads.append((commit_sha, path))
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("audit escaped its exact commit")
        return self.files.get(path)

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)

    def iter_paths(self, commit_sha: str, prefix: str) -> Iterator[str]:
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("path scan escaped its exact commit")
        yield from sorted(path for path in self.files if path.startswith(prefix))


@dataclass(frozen=True)
class FixtureBlobEntry:
    commit_sha: str
    path: str
    blob_sha: str
    size: int | None


class BlobEntryFixturePort(FixturePort):
    def __init__(self, files: dict[str, bytes], *, entry_commit_sha: str = PINNED_COMMIT) -> None:
        super().__init__(files)
        self.entry_commit_sha = entry_commit_sha
        self.directory_enumerations = 0
        self.blob_reads = 0
        self.object_path_reads = 0

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        if path.startswith(OBJECT_DIRECTORY_PREFIX):
            self.object_path_reads += 1
        return super().read_file(commit_sha, path)

    def iter_file_entries(self, commit_sha: str, prefix: str) -> Iterator[FixtureBlobEntry]:
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("blob-entry iterator escaped its exact commit")
        if prefix != OBJECT_DIRECTORY_PREFIX:
            raise AssertionError("blob-entry iterator received an unexpected prefix")
        self.directory_enumerations += 1
        for path in sorted(path for path in self.files if path.startswith(prefix)):
            raw = self.files[path]
            git_header = f"blob {len(raw)}\\x00".encode("ascii")
            yield FixtureBlobEntry(
                commit_sha=self.entry_commit_sha,
                path=path,
                blob_sha=hashlib.sha1(git_header + raw).hexdigest(),
                size=len(raw),
            )

    def read_blob_entry(self, entry: FixtureBlobEntry) -> bytes:
        self.blob_reads += 1
        raw = self.files[entry.path]
        git_header = f"blob {len(raw)}\\x00".encode("ascii")
        if hashlib.sha1(git_header + raw).hexdigest() != entry.blob_sha:
            raise AssertionError("fixture blob SHA does not match content")
        return raw


def object_bytes(family: str, number: int) -> bytes:
    formats = {
        "knowledge_records": "sfra.knowledge-record.v1",
        "interaction_records": "sfra.interaction-record.v1",
        "facet_assignments": "sfra.facet-assignment.v1",
        "computation_artifacts": "sfra.computation-artifact.v1",
    }
    return canonical_json_bytes({
        "format": formats.get(family, f"sfra.{family}.v1"),
        "schema_version": 1,
        "synthetic_id": f"{family}-{number}",
        "value": number,
    })


def object_path(digest: str) -> str:
    return f"{OBJECT_DIRECTORY_PREFIX}{digest.split(':', 1)[1]}.json"


def build_fixture(
    objects_by_family: dict[str, list[bytes]],
) -> FixturePort:
    files: dict[str, bytes] = {}
    pointers: dict[str, dict[str, object]] = {}

    for family in CATALOGUE_FAMILIES:
        object_values = objects_by_family.get(family, [])
        digests: list[str] = []
        for raw in object_values:
            digest = content_digest(raw)
            digests.append(digest)
            files[object_path(digest)] = raw

        ordered, membership, _ = build_catalogue_indexes(digests)
        pair = CatalogueIndexPair(ordered, membership)
        files.update({
            f"{INDEX_NODE_PATH_PREFIX}{digest.split(':', 1)[1]}.json": raw
            for digest, raw in pair.created_nodes.items()
        })
        root_bytes = pair.root_descriptor()
        root_sha = content_digest(root_bytes)
        root_path = (
            f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
            f"{root_sha.split(':', 1)[1]}.json"
        )
        files[root_path] = root_bytes
        pointers[family] = {
            "count": len(digests),
            "path": root_path,
            "sha256": root_sha,
        }

    catalogue = {
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": 0,
        "branch": MEMORY_BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": f"{MEMORY_ROOT}taxonomy/core-v1.json",
            "sha256": None,
            "status": "draft",
        },
        "source_snapshots": [],
        "catalogue_indexes": pointers,
        "event_head": None,
        "updated_at": None,
    }
    files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)
    return FixturePort(files)


def populated_fixture() -> FixturePort:
    return build_fixture({
        family: [object_bytes(family, 1), object_bytes(family, 2)]
        for family in CATALOGUE_FAMILIES
    })


def test_audit_catalogue_objects_reconciles_all_four_families_at_exact_commit() -> None:
    port = populated_fixture()

    report = audit_catalogue_object_files(port, PINNED_COMMIT, page_size=2)

    assert report.commit_sha == PINNED_COMMIT
    assert report.family_counts == tuple((family, 2) for family in CATALOGUE_FAMILIES)
    assert report.object_file_count == 8
    assert report.object_total_bytes == sum(
        len(raw)
        for raw in port.files.values()
        if raw.startswith(b'{"format":"sfra.')
    )
    assert port.reads
    assert {commit for commit, _path in port.reads} == {PINNED_COMMIT}


def test_audit_catalogue_objects_accepts_four_empty_membership_roots() -> None:
    port = build_fixture({})

    report = audit_catalogue_object_files(port, PINNED_COMMIT)

    assert report.family_counts == tuple((family, 0) for family in CATALOGUE_FAMILIES)
    assert report.object_file_count == 0
    assert report.object_total_bytes == 0


def test_audit_catalogue_objects_rejects_indexed_object_with_missing_file() -> None:
    port = populated_fixture()
    object_file = next(path for path in port.files if path.startswith(OBJECT_DIRECTORY_PREFIX))
    del port.files[object_file]

    with pytest.raises(CatalogueObjectAuditError, match="missing object files"):
        audit_catalogue_object_files(port, PINNED_COMMIT, page_size=2)


def test_audit_catalogue_objects_rejects_unindexed_orphan_file() -> None:
    port = populated_fixture()
    orphan = object_bytes("orphan", 1)
    digest = content_digest(orphan)
    port.files[object_path(digest)] = orphan

    with pytest.raises(CatalogueObjectAuditError, match="orphaned"):
        audit_catalogue_object_files(port, PINNED_COMMIT, page_size=2)


def test_audit_catalogue_objects_rejects_corrupt_content_addressed_file() -> None:
    port = populated_fixture()
    object_file = next(path for path in port.files if path.startswith(OBJECT_DIRECTORY_PREFIX))
    port.files[object_file] = canonical_json_bytes({"format": "sfra.corrupt.v1"})

    with pytest.raises(CatalogueObjectAuditError, match="digest mismatch"):
        audit_catalogue_object_files(port, PINNED_COMMIT)


def test_audit_catalogue_objects_rejects_duplicate_cross_family_membership() -> None:
    shared = object_bytes("shared", 1)
    port = build_fixture({
        CATALOGUE_FAMILIES[0]: [shared],
        CATALOGUE_FAMILIES[1]: [shared],
    })

    with pytest.raises(CatalogueObjectAuditError, match="duplicate object digest"):
        audit_catalogue_object_files(port, PINNED_COMMIT)


def test_audit_catalogue_objects_rejects_object_indexed_under_wrong_family() -> None:
    knowledge_object = object_bytes("knowledge_records", 1)
    port = build_fixture({
        "interaction_records": [knowledge_object],
    })

    with pytest.raises(
        CatalogueObjectAuditError,
        match="object type or schema version does not match its indexed interaction_records family",
    ):
        audit_catalogue_object_files(port, PINNED_COMMIT)


def test_audit_catalogue_objects_rejects_wrong_family_schema_version() -> None:
    raw = canonical_json_bytes({
        "format": "sfra.knowledge-record.v1",
        "schema_version": 2,
        "synthetic_id": "knowledge-1",
        "value": 1,
    })
    port = build_fixture({
        "knowledge_records": [raw],
    })

    with pytest.raises(
        CatalogueObjectAuditError,
        match="object type or schema version does not match its indexed knowledge_records family",
    ):
        audit_catalogue_object_files(port, PINNED_COMMIT)


def test_audit_catalogue_objects_rejects_noncanonical_object_json() -> None:
    raw = b'{"format":"sfra.object.v1","schema_version":1,"schema_version":1}'
    digest = content_digest(raw)
    port = build_fixture({CATALOGUE_FAMILIES[0]: [raw]})

    with pytest.raises(CatalogueObjectAuditError, match="canonical UTF-8 JSON object"):
        audit_catalogue_object_files(port, PINNED_COMMIT)


@pytest.mark.parametrize("page_size", [0, -1, 257, True])
def test_audit_catalogue_objects_rejects_invalid_page_size(page_size: int) -> None:
    with pytest.raises(CatalogueObjectAuditError, match="page size"):
        audit_catalogue_object_files(populated_fixture(), PINNED_COMMIT, page_size=page_size)



def test_audit_catalogue_objects_consumes_blob_entries_without_rewalking_object_paths() -> None:
    objects = {
        family: [object_bytes(family, number) for number in range(1, 101)]
        for family in CATALOGUE_FAMILIES
    }
    fixture = build_fixture(objects)
    port = BlobEntryFixturePort(fixture.files)

    report = audit_catalogue_object_files(port, PINNED_COMMIT, page_size=32)

    assert report.object_file_count == 400
    assert report.family_counts == tuple((family, 100) for family in CATALOGUE_FAMILIES)
    assert port.directory_enumerations == 1
    assert port.blob_reads == 400
    assert port.object_path_reads == 0
    assert {commit for commit, _path in port.reads} == {PINNED_COMMIT}


def test_audit_catalogue_objects_rejects_blob_entry_from_another_commit() -> None:
    fixture = populated_fixture()
    port = BlobEntryFixturePort(
        fixture.files,
        entry_commit_sha="b" * 40,
    )

    with pytest.raises(
        CatalogueObjectAuditError,
        match="object blob entry is not pinned to the audited commit",
    ):
        audit_catalogue_object_files(port, PINNED_COMMIT)

    assert port.directory_enumerations == 1
    assert port.blob_reads == 0
