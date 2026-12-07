from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import sqlite3

import pytest

from sfra_indexer import (
    CloudIndexVerificationError,
    GitCommitSourceRevision,
    ImmutableImportSourceRevision,
    SourceRevision,
    index_vault,
    parse_cloud_index_attestation,
    verify_materialized_cloud_index,
)
import sfra_indexer.cloud_index_verifier as verifier


def _canonical(value):
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _sha(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _inventory(root):
    docs = []
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower() == ".md":
            raw = path.read_bytes()
            docs.append({
                "path": path.relative_to(root).as_posix(),
                "byte_size": len(raw),
                "sha256": _sha(raw),
            })
    docs.sort(key=lambda row: row["path"].encode("utf-8"))
    return _canonical({"format": "sfra.e1.markdown-inventory.v1", "documents": docs})


def _fixture(tmp_path, source_revision=None):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "nested").mkdir()
    (root / "nested" / "note.md").write_bytes("# Заголовок\r\n\r\nТекст 🧪.\r\n".encode("utf-8"))
    (root / "empty.MD").write_bytes(b"")
    (root / "ignored.txt").write_text("not indexed", encoding="utf-8")

    result = index_vault(root, tmp_path / "sidecar")
    db_path = Path(result.database_path)
    inventory = _inventory(root)
    connection = sqlite3.connect(db_path)
    try:
        document_count = connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        active_document_count = connection.execute(
            "SELECT COUNT(*) FROM documents WHERE status='active'"
        ).fetchone()[0]
        node_count = connection.execute("SELECT COUNT(*) FROM structural_nodes").fetchone()[0]
        active_node_count = connection.execute(
            "SELECT COUNT(*) FROM structural_nodes "
            "WHERE status IN ('active','ambiguous') AND stale_generation IS NULL"
        ).fetchone()[0]
        passage_count = connection.execute("SELECT COUNT(*) FROM passages").fetchone()[0]
        parser_rows = connection.execute(
            "SELECT DISTINCT parser_name, parser_version FROM documents WHERE status='active'"
        ).fetchall()
    finally:
        connection.close()

    parser_identities = [
        {"name": name, "version": version}
        for name, version in sorted(
            parser_rows, key=lambda pair: (pair[0].encode("utf-8"), pair[1].encode("utf-8"))
        )
    ]
    database = db_path.read_bytes()
    if source_revision is None:
        source_revision = {"kind": "git_commit", "commit_sha": "a" * 40}
    attestation = {
        "attestation_version": 1,
        "format": "sfra.e1.cloud-index-attestation.v1",
        "source_revision": source_revision,
        "markdown_inventory": {
            "format": "sfra.e1.markdown-inventory.v1",
            "path": "markdown-inventory.json",
            "sha256": _sha(inventory),
            "document_count": len(json.loads(inventory)["documents"]),
        },
        "indexer_identity": {
            "name": "sfra-structural-indexer",
            "version": importlib.metadata.version("sfra-structural-indexer"),
        },
        "parser_identities": parser_identities,
        "sqlite_schema_identity": {"engine": "sqlite", "schema_info_version": 2},
        "database": {
            "path": "state/structure.sqlite3",
            "sha256": _sha(database),
            "byte_size": len(database),
        },
        "counts": {
            "document_count": document_count,
            "active_document_count": active_document_count,
            "node_count": node_count,
            "active_node_count": active_node_count,
            "passage_count": passage_count,
        },
    }
    return root, db_path, inventory, attestation


def _expected_revision(value):
    """Convert fixture wire data to the independent E1-owned tagged value."""
    if isinstance(value, dict):
        if value.get("kind") == "git_commit":
            return GitCommitSourceRevision(value.get("commit_sha"))
        if value.get("kind") == "immutable_import":
            return ImmutableImportSourceRevision(value.get("import_id"))
    return value


def _verify(root, db_path, inventory, attestation, expected_source_revision=None):
    if expected_source_revision is None:
        expected_source_revision = attestation["source_revision"]
    return verify_materialized_cloud_index(
        db_path,
        root,
        attestation=_canonical(attestation),
        markdown_inventory=inventory,
        expected_source_revision=_expected_revision(expected_source_revision),
    )


def test_verifies_git_backed_materialized_index_and_preserves_database_bytes(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    before = db_path.read_bytes()

    report = _verify(root, db_path, inventory, attestation)

    assert report.source_revision == GitCommitSourceRevision("a" * 40)
    assert report.schema_info_version == 2
    assert report.markdown_document_count == 2
    assert report.active_document_count == 2
    assert report.database_sha256 == _sha(before)
    assert db_path.read_bytes() == before


def test_immutable_import_revision_is_opaque_and_never_coerced(tmp_path):
    import_id = "vault-import:opaque:Ω-2026-11-19"
    root, db_path, inventory, attestation = _fixture(
        tmp_path, {"kind": "immutable_import", "import_id": import_id}
    )

    report = _verify(root, db_path, inventory, attestation)

    assert report.source_revision == ImmutableImportSourceRevision(import_id)
    assert report.source_revision.to_dict() == {
        "kind": "immutable_import", "import_id": import_id
    }


def test_attestation_rejects_duplicate_keys_and_noncanonical_json():
    with pytest.raises(CloudIndexVerificationError) as duplicate:
        parse_cloud_index_attestation(b'{"format":"x","format":"y"}')
    assert duplicate.value.code == "attestation_invalid"

    with pytest.raises(CloudIndexVerificationError) as noncanonical:
        parse_cloud_index_attestation(b'{ "format": "x" }')
    assert noncanonical.value.code == "attestation_invalid"


def test_rejects_source_tree_drift_against_inventory(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    (root / "nested" / "note.md").write_bytes(b"# changed\n")

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "inventory_mismatch"


def test_rejects_database_digest_mismatch_before_sqlite_inspection(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    db_path.write_bytes(db_path.read_bytes() + b"x")

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "database_digest_mismatch"


def test_rejects_parser_identity_mismatch(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    attestation["parser_identities"] = [{"name": "other-parser", "version": "0"}]

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "parser_identity_mismatch"


def test_rejects_corrupt_node_even_when_database_digest_is_recomputed(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE structural_nodes SET content_hash=? WHERE node_type='paragraph'",
            ("sha256:" + "0" * 64,),
        )
        connection.commit()
    finally:
        connection.close()
    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_content_mismatch"


def test_rejects_schema_version_mismatch_without_migration(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("UPDATE schema_info SET schema_version=1 WHERE singleton=1")
        connection.commit()
    finally:
        connection.close()
    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "schema_mismatch"
    connection = sqlite3.connect(db_path)
    try:
        assert connection.execute(
            "SELECT schema_version FROM schema_info WHERE singleton=1"
        ).fetchone()[0] == 1
    finally:
        connection.close()


def test_rejects_symlink_in_materialized_tree(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    target = root / "nested" / "note.md"
    link = root / "linked.md"
    link.symlink_to(target)

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "filesystem_unsafe"


def test_rejects_ambiguous_or_mutable_import_identifiers(tmp_path):
    for import_id in ("", "latest", " current ", "\x00import"):
        with pytest.raises(CloudIndexVerificationError):
            parse_cloud_index_attestation(_canonical({
                "attestation_version": 1,
                "format": "sfra.e1.cloud-index-attestation.v1",
                "source_revision": {"kind": "immutable_import", "import_id": import_id},
                "markdown_inventory": {
                    "format": "sfra.e1.markdown-inventory.v1",
                    "path": "markdown-inventory.json",
                    "sha256": "sha256:" + "0" * 64,
                    "document_count": 0,
                },
                "indexer_identity": {"name": "sfra-structural-indexer", "version": "0.2.0"},
                "parser_identities": [],
                "sqlite_schema_identity": {"engine": "sqlite", "schema_info_version": 2},
                "database": {
                    "path": "state/structure.sqlite3",
                    "sha256": "sha256:" + "0" * 64,
                    "byte_size": 0,
                },
                "counts": {
                    "document_count": 0, "active_document_count": 0, "node_count": 0,
                    "active_node_count": 0, "passage_count": 0,
                },
            }))


def test_source_revision_failure_has_its_own_stable_code(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    attestation["source_revision"] = {"kind": "unknown_revision", "id": "x"}

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "source_revision_invalid"


def test_rejects_unexpected_schema_table(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("CREATE TABLE unexpected_cloud_table (value TEXT)")
        connection.commit()
    finally:
        connection.close()
    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "schema_mismatch"


def test_distinguishes_foreign_key_failure(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE structural_nodes SET document_pk=999999 "
            "WHERE node_pk=(SELECT MIN(node_pk) FROM structural_nodes)"
        )
        connection.commit()
    finally:
        connection.close()
    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "foreign_key_failure"


def test_rejects_event_history_corruption_even_with_matching_database_digest(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE node_match_events SET event_type='not-an-e1-event' "
            "WHERE event_pk=(SELECT MIN(event_pk) FROM node_match_events)"
        )
        connection.commit()
    finally:
        connection.close()
    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_history_mismatch"


def test_rejects_node_coordinate_corruption_even_with_matching_database_digest(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE structural_nodes SET char_start=char_start+1 "
            "WHERE node_pk=(SELECT MIN(node_pk) FROM structural_nodes)"
        )
        connection.commit()
    finally:
        connection.close()
    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_span_mismatch"


def test_rejects_extra_markdown_file_and_invalid_utf8_markdown(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    (root / "extra.md").write_text("not indexed", encoding="utf-8")
    with pytest.raises(CloudIndexVerificationError) as extra:
        _verify(root, db_path, inventory, attestation)
    assert extra.value.code == "inventory_mismatch"

    (root / "extra.md").unlink()
    (root / "bad.md").write_bytes(b"\xff")
    with pytest.raises(CloudIndexVerificationError) as invalid:
        _verify(root, db_path, inventory, attestation)
    assert invalid.value.code == "filesystem_unsafe"


def test_rejects_malformed_inventory_bytes_without_partial_report(tmp_path):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    with pytest.raises(CloudIndexVerificationError) as error:
        verify_materialized_cloud_index(
            db_path, root, attestation=_canonical(attestation), markdown_inventory=b"\xff",
            expected_source_revision=_expected_revision(attestation["source_revision"]),
        )
    assert error.value.code == "inventory_invalid"
    assert str(root) not in str(error.value)


def test_verification_report_is_deterministic_for_identical_fixture(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    first = _verify(root, db_path, inventory, attestation)
    second = _verify(root, db_path, inventory, attestation)
    assert first == second


def test_verifier_has_no_provider_or_e3_import_dependency():
    import ast

    source = (Path(__file__).parents[1] / "sfra_indexer" / "cloud_index_verifier.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = {
        name for name in imported
        if name.startswith(("sfra_context_integrations", "boto3", "botocore",
                            "google.cloud", "azure", "requests"))
        or name.endswith("cloud_snapshot_v2")
    }
    assert forbidden == set()


def test_detects_source_file_replacement_during_read(tmp_path, monkeypatch):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    target = root / "nested" / "note.md"
    os_module = __import__("os")
    original_read = os_module.read
    target_inode = target.stat().st_ino
    replaced = False

    def racing_read(fd, size):
        nonlocal replaced
        chunk = original_read(fd, size)
        if not replaced and os_module.fstat(fd).st_ino == target_inode:
            replaced = True
            target.unlink()
            target.write_bytes(b"replacement after open\n")
        return chunk

    monkeypatch.setattr("sfra_indexer.cloud_index_verifier.os.read", racing_read)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "filesystem_race"


def test_missing_materialized_root_has_safe_typed_failure(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    root.rename(tmp_path / "moved-vault")

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "filesystem_unsafe"
    assert str(root) not in str(error.value)
    assert error.value.__cause__ is None


def test_race_failure_does_not_retain_raw_os_exception(tmp_path, monkeypatch):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    target = root / "nested" / "note.md"
    os_module = __import__("os")
    original_read = os_module.read
    target_inode = target.stat().st_ino
    replaced = False

    def racing_read(fd, size):
        nonlocal replaced
        chunk = original_read(fd, size)
        if not replaced and os_module.fstat(fd).st_ino == target_inode:
            replaced = True
            target.unlink()
        return chunk

    monkeypatch.setattr("sfra_indexer.cloud_index_verifier.os.read", racing_read)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "filesystem_race"
    assert error.value.__cause__ is None
    assert str(root) not in str(error.value)


def _refresh_attestation(root, db_path, attestation):
    inventory = _inventory(root)
    connection = sqlite3.connect(db_path)
    try:
        counts = {
            "document_count": connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
            "active_document_count": connection.execute(
                "SELECT COUNT(*) FROM documents WHERE status='active'"
            ).fetchone()[0],
            "node_count": connection.execute("SELECT COUNT(*) FROM structural_nodes").fetchone()[0],
            "active_node_count": connection.execute(
                "SELECT COUNT(*) FROM structural_nodes "
                "WHERE status IN ('active','ambiguous') AND stale_generation IS NULL"
            ).fetchone()[0],
            "passage_count": connection.execute("SELECT COUNT(*) FROM passages").fetchone()[0],
        }
        parsers = connection.execute(
            "SELECT DISTINCT parser_name, parser_version FROM documents WHERE status='active'"
        ).fetchall()
    finally:
        connection.close()
    attestation["markdown_inventory"]["sha256"] = _sha(inventory)
    attestation["markdown_inventory"]["document_count"] = len(json.loads(inventory)["documents"])
    attestation["parser_identities"] = [
        {"name": name, "version": version}
        for name, version in sorted(
            parsers, key=lambda pair: (pair[0].encode("utf-8"), pair[1].encode("utf-8"))
        )
    ]
    attestation["counts"] = counts
    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)
    return inventory


def _retired_heading_parent_fixture(tmp_path, *, reintroduce=False):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    note = root / "nested" / "note.md"
    note.write_text("Текст 🧪.\n", encoding="utf-8")
    index_vault(root, tmp_path / "sidecar")
    note.write_text("Текст 🧪. Обновлено.\n", encoding="utf-8")
    index_vault(root, tmp_path / "sidecar")
    if reintroduce:
        note.write_text(
            "Текст 🧪. Ещё обновлено.\n\n# Заголовок\n\nНовый раздел.\n",
            encoding="utf-8",
        )
        index_vault(root, tmp_path / "sidecar")
    inventory = _refresh_attestation(root, db_path, attestation)

    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        parent = connection.execute(
            """SELECT node_pk, node_id, stale_generation, document_pk
               FROM structural_nodes
               WHERE node_type='heading' AND status='stale'
               ORDER BY node_pk LIMIT 1"""
        ).fetchone()
        assert parent is not None
        child = connection.execute(
            """SELECT node_pk, node_id, parent_node_pk
               FROM structural_nodes
               WHERE document_pk=? AND node_type='paragraph'
                 AND status IN ('active', 'ambiguous')
                 AND stale_generation IS NULL AND raw_text LIKE '%Текст%'
               ORDER BY node_pk LIMIT 1""",
            (parent["document_pk"],),
        ).fetchone()
        assert child is not None
        retired_generation = parent["stale_generation"]
        retired_child_version = connection.execute(
            """SELECT node_version_pk, node_pk, generation, parent_node_id
               FROM node_versions
               WHERE generation=? AND node_type='paragraph'
                 AND raw_text LIKE '%Текст%'
               ORDER BY node_version_pk LIMIT 1""",
            (retired_generation,),
        ).fetchone()
        assert retired_child_version is not None
        assert connection.execute(
            """SELECT 1 FROM node_versions
               WHERE node_pk=? AND generation>? LIMIT 1""",
            (retired_child_version["node_pk"], retired_generation),
        ).fetchone() is not None
        new_parent = None
        if reintroduce:
            new_parent = connection.execute(
                """SELECT node_pk, node_id, created_generation FROM structural_nodes
                   WHERE document_pk=? AND node_type='heading'
                     AND node_id != ?
                   ORDER BY node_pk DESC LIMIT 1""",
                (parent["document_pk"], parent["node_id"]),
            ).fetchone()
            assert new_parent is not None
            assert new_parent["node_id"] != parent["node_id"]
            assert new_parent["created_generation"] > parent["stale_generation"]
    finally:
        connection.close()

    return (
        root, db_path, inventory, attestation,
        dict(parent), dict(child), dict(retired_child_version),
        dict(new_parent) if new_parent is not None else None,
    )


def test_accepts_historical_parent_link_before_parent_retirement(tmp_path):
    root, db_path, inventory, attestation, parent, child, _retired, _new = (
        _retired_heading_parent_fixture(tmp_path)
    )
    connection = sqlite3.connect(db_path)
    try:
        before_retirement = connection.execute(
            """SELECT generation, parent_node_id FROM node_versions
               WHERE parent_node_id=? AND generation < ?
               ORDER BY generation LIMIT 1""",
            (parent["node_id"], parent["stale_generation"]),
        ).fetchone()
        assert before_retirement is not None
        assert before_retirement[1] == parent["node_id"]
        assert before_retirement[0] < parent["stale_generation"]
    finally:
        connection.close()

    assert _verify(root, db_path, inventory, attestation).node_count > 0


def test_rejects_historical_parent_link_after_parent_retirement_with_recomputed_digest(
    tmp_path,
):
    root, db_path, _inventory, attestation, parent, _child, retired_version, _new = (
        _retired_heading_parent_fixture(tmp_path)
    )
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE node_versions SET parent_node_id=? WHERE node_version_pk=?",
            (parent["node_id"], retired_version["node_version_pk"]),
        )
        connection.commit()
    finally:
        connection.close()

    inventory = _refresh_attestation(root, db_path, attestation)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_generation_mismatch"


def test_rejects_current_child_reference_to_stale_parent_with_recomputed_digest(
    tmp_path,
):
    root, db_path, _inventory, attestation, parent, child, _retired, _new = (
        _retired_heading_parent_fixture(tmp_path)
    )
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE structural_nodes SET parent_node_pk=? WHERE node_pk=?",
            (parent["node_pk"], child["node_pk"]),
        )
        connection.execute(
            """UPDATE node_versions SET parent_node_id=?
               WHERE node_pk=? AND version_no=(
                   SELECT MAX(version_no) FROM node_versions WHERE node_pk=?
               )""",
            (parent["node_id"], child["node_pk"], child["node_pk"]),
        )
        connection.commit()
    finally:
        connection.close()

    inventory = _refresh_attestation(root, db_path, attestation)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_reference_mismatch"


def test_reintroduced_parent_does_not_revive_retired_parent_identity(
    tmp_path,
):
    root, db_path, _inventory, attestation, parent, _child, retired_version, new_parent = (
        _retired_heading_parent_fixture(tmp_path, reintroduce=True)
    )
    assert new_parent is not None
    assert new_parent["node_id"] != parent["node_id"]

    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE node_versions SET parent_node_id=? WHERE node_version_pk=?",
            (parent["node_id"], retired_version["node_version_pk"]),
        )
        connection.commit()
    finally:
        connection.close()

    inventory = _refresh_attestation(root, db_path, attestation)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_generation_mismatch"


def test_verifies_deleted_document_and_retained_node_history(tmp_path):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    note = root / "nested" / "note.md"
    note.write_text("# Revised\n\nA second indexed generation.\n", encoding="utf-8")
    index_vault(root, tmp_path / "sidecar")
    note.unlink()
    index_vault(root, tmp_path / "sidecar")

    inventory = _refresh_attestation(root, db_path, attestation)
    report = _verify(root, db_path, inventory, attestation)

    assert report.document_count == 2
    assert report.active_document_count == 1
    assert report.node_count > report.active_node_count


def test_rejects_corrupt_historical_node_version(tmp_path):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    note = root / "nested" / "note.md"
    note.write_text("# Revised\n\nA second indexed generation.\n", encoding="utf-8")
    index_vault(root, tmp_path / "sidecar")
    inventory = _refresh_attestation(root, db_path, attestation)

    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE node_versions SET raw_text='tampered history' "
            "WHERE node_version_pk=(SELECT MIN(node_version_pk) FROM node_versions)"
        )
        connection.commit()
    finally:
        connection.close()
    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code in {"node_content_mismatch", "node_version_mismatch"}


def test_public_source_revision_union_is_exported():
    assert SourceRevision == (GitCommitSourceRevision | ImmutableImportSourceRevision)


def test_rejects_traversal_path_in_canonical_inventory(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    obj = json.loads(inventory)
    obj["documents"][0]["path"] = "../outside.md"
    forged_inventory = _canonical(obj)
    attestation["markdown_inventory"]["sha256"] = _sha(forged_inventory)
    attestation["markdown_inventory"]["document_count"] = len(obj["documents"])

    with pytest.raises(CloudIndexVerificationError) as error:
        verify_materialized_cloud_index(
            db_path, root, attestation=_canonical(attestation),
            markdown_inventory=forged_inventory,
            expected_source_revision=_expected_revision(attestation["source_revision"]),
        )
    assert error.value.code == "inventory_invalid"


@pytest.mark.parametrize(
    ("attested_revision", "outer_revision"),
    [
        (
            {"kind": "git_commit", "commit_sha": "a" * 40},
            {"kind": "git_commit", "commit_sha": "b" * 40},
        ),
        (
            {"kind": "immutable_import", "import_id": "vault-import:exact-A"},
            {"kind": "immutable_import", "import_id": "vault-import:exact-B"},
        ),
    ],
)
def test_rejects_attestation_revision_not_bound_to_outer_verified_revision(
    tmp_path, attested_revision, outer_revision
):
    root, db_path, inventory, attestation = _fixture(tmp_path, attested_revision)

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(
            root,
            db_path,
            inventory,
            attestation,
            expected_source_revision=outer_revision,
        )

    assert error.value.code == "source_revision_mismatch"


def test_rejects_malformed_outer_source_revision_argument(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(
            root,
            db_path,
            inventory,
            attestation,
            expected_source_revision="not-a-tagged-source-revision",
        )
    assert error.value.code == "source_revision_invalid"


def test_rejects_directory_symlink_swap_before_outside_markdown_is_opened(
    tmp_path, monkeypatch
):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_note = outside / "note.md"
    outside_note.write_bytes(b"outside must never be opened")
    nested = root / "nested"
    moved = root / "nested-original"
    opened_markdown: list[tuple[str, ...]] = []
    original_open_directory = verifier._open_directory_at
    original_read_digest = verifier._read_markdown_digest
    swapped = False

    def racing_open_directory(parent_fd, name):
        nonlocal swapped
        if name == "nested" and not swapped:
            swapped = True
            nested.rename(moved)
            nested.symlink_to(outside, target_is_directory=True)
        return original_open_directory(parent_fd, name)

    def track_markdown_open(root_fd, canonical_root, components, expected_stat):
        opened_markdown.append(components)
        return original_read_digest(root_fd, canonical_root, components, expected_stat)

    monkeypatch.setattr(verifier, "_open_directory_at", racing_open_directory)
    monkeypatch.setattr(verifier, "_read_markdown_digest", track_markdown_open)

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)

    assert error.value.code == "filesystem_race"
    assert swapped
    assert ("nested", "note.md") not in opened_markdown
    assert outside_note.read_bytes() == b"outside must never be opened"


def test_non_markdown_attachments_are_never_opened_or_read(tmp_path, monkeypatch):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    opened: list[tuple[str, ...]] = []
    original = verifier._open_beneath

    def track_open(root_fd, components):
        opened.append(components)
        return original(root_fd, components)

    monkeypatch.setattr(verifier, "_open_beneath", track_open)
    _verify(root, db_path, inventory, attestation)

    assert ("ignored.txt",) not in opened
    assert ("nested", "note.md") in opened
    assert ("empty.MD",) in opened


@pytest.mark.parametrize(
    ("array_key", "array_limit", "raw"),
    [
        (
            "parser_identities",
            1,
            b'{"parser_identities":[{"name":"a","version":"1"},{"name":"b","version":"2"}, !]}',
        ),
        (
            "documents",
            1,
            b'{"documents":[{"path":"a.md"},{"path":"b.md"}, !]}',
        ),
    ],
)
def test_bounded_json_arrays_stop_at_first_item_over_limit(array_key, array_limit, raw):
    # The third token is deliberately malformed. An incremental parser must
    # report the resource ceiling on item two without parsing the malformed tail.
    with pytest.raises(CloudIndexVerificationError) as error:
        verifier._canonical_object(
            raw,
            max_bytes=verifier.MAX_ATTESTATION_BYTES,
            bounded_arrays={array_key: array_limit},
        )
    assert error.value.code == "resource_limit_exceeded"


def test_resource_limits_enforce_exact_boundaries_and_one_over(tmp_path, monkeypatch):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    raw_attestation = _canonical(attestation)
    parsed = parse_cloud_index_attestation(raw_attestation)

    monkeypatch.setattr(verifier, "MAX_ATTESTATION_BYTES", len(raw_attestation))
    assert parse_cloud_index_attestation(raw_attestation).source_revision == parsed.source_revision
    monkeypatch.setattr(verifier, "MAX_ATTESTATION_BYTES", len(raw_attestation) - 1)
    with pytest.raises(CloudIndexVerificationError) as attestation_error:
        parse_cloud_index_attestation(raw_attestation)
    assert attestation_error.value.code == "resource_limit_exceeded"

    rows = json.loads(inventory)["documents"]
    max_document = max(row["byte_size"] for row in rows)
    total_bytes = sum(row["byte_size"] for row in rows)
    monkeypatch.setattr(verifier, "MAX_INVENTORY_BYTES", len(inventory))
    monkeypatch.setattr(verifier, "MAX_MARKDOWN_DOCUMENTS", len(rows))
    monkeypatch.setattr(verifier, "MAX_MARKDOWN_DOCUMENT_BYTES", max_document)
    monkeypatch.setattr(verifier, "MAX_TOTAL_MARKDOWN_BYTES", total_bytes)
    verifier._validate_inventory(inventory, inventory, parsed)

    monkeypatch.setattr(verifier, "MAX_INVENTORY_BYTES", len(inventory) - 1)
    with pytest.raises(CloudIndexVerificationError) as inventory_error:
        verifier._validate_inventory(inventory, inventory, parsed)
    assert inventory_error.value.code == "resource_limit_exceeded"

    monkeypatch.setattr(verifier, "MAX_INVENTORY_BYTES", len(inventory))
    monkeypatch.setattr(verifier, "MAX_MARKDOWN_DOCUMENTS", len(rows) - 1)
    with pytest.raises(CloudIndexVerificationError) as row_error:
        verifier._validate_inventory(inventory, inventory, parsed)
    assert row_error.value.code == "resource_limit_exceeded"

    monkeypatch.setattr(verifier, "MAX_MARKDOWN_DOCUMENTS", len(rows))
    monkeypatch.setattr(verifier, "MAX_MARKDOWN_DOCUMENT_BYTES", max_document - 1)
    with pytest.raises(CloudIndexVerificationError) as document_error:
        verifier._validate_inventory(inventory, inventory, parsed)
    assert document_error.value.code == "resource_limit_exceeded"

    monkeypatch.setattr(verifier, "MAX_MARKDOWN_DOCUMENT_BYTES", max_document)
    monkeypatch.setattr(verifier, "MAX_TOTAL_MARKDOWN_BYTES", total_bytes - 1)
    with pytest.raises(CloudIndexVerificationError) as aggregate_error:
        verifier._validate_inventory(inventory, inventory, parsed)
    assert aggregate_error.value.code == "resource_limit_exceeded"


def test_tree_entry_and_markdown_path_limits_are_enforced(tmp_path, monkeypatch):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    expected_files = verifier._collect_source_files(root)
    assert len(expected_files) == 2

    # The tree contains nested/, empty.MD, ignored.txt and nested/note.md.
    monkeypatch.setattr(verifier, "MAX_SOURCE_TREE_ENTRIES", 5)
    assert len(verifier._collect_source_files(root)) == 2
    monkeypatch.setattr(verifier, "MAX_SOURCE_TREE_ENTRIES", 4)
    with pytest.raises(CloudIndexVerificationError) as tree_error:
        verifier._collect_source_files(root)
    assert tree_error.value.code == "resource_limit_exceeded"

    assert verifier._safe_path("p" * 4096) == "p" * 4096
    with pytest.raises(CloudIndexVerificationError) as path_error:
        verifier._safe_path("p" * 4097)
    assert path_error.value.code == "resource_limit_exceeded"


def test_parser_identity_count_limit_has_exact_and_over_boundary(tmp_path, monkeypatch):
    _root, _db_path, _inventory, attestation = _fixture(tmp_path)
    raw = _canonical(attestation)
    count = len(attestation["parser_identities"])
    assert count > 0

    monkeypatch.setattr(verifier, "MAX_PARSER_IDENTITIES", count)
    assert len(parse_cloud_index_attestation(raw).parser_identities) == count
    monkeypatch.setattr(verifier, "MAX_PARSER_IDENTITIES", count - 1)
    with pytest.raises(CloudIndexVerificationError) as error:
        parse_cloud_index_attestation(raw)
    assert error.value.code == "resource_limit_exceeded"


def test_rejects_historical_node_version_parent_from_another_document(tmp_path):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    # Add a second document in generation 2 so the corruption target can be
    # replaced with a real Node ID belonging to a different document.
    (root / "other.md").write_text(
        "# Other document\n\nSeparate identity.\n", encoding="utf-8"
    )
    note = root / "nested" / "note.md"
    # Keep the heading stable so its child receives a second saved version
    # while retaining a non-null parent reference in the historical row.
    note.write_text("# Заголовок\n\nТекст второго поколения.\n", encoding="utf-8")
    index_vault(root, tmp_path / "sidecar")
    inventory = _refresh_attestation(root, db_path, attestation)

    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(
            """
            SELECT old.node_version_pk, current.document_pk
            FROM node_versions AS old
            JOIN structural_nodes AS current ON current.node_pk=old.node_pk
            WHERE old.version_no=1 AND old.parent_node_id IS NOT NULL
              AND EXISTS (
                  SELECT 1 FROM node_versions AS newer
                  WHERE newer.node_pk=old.node_pk AND newer.version_no > old.version_no
              )
            ORDER BY old.node_version_pk
            LIMIT 1
            """
        ).fetchone()
        assert row is not None
        other = connection.execute(
            "SELECT node_id FROM structural_nodes WHERE document_pk != ? "
            "ORDER BY node_pk LIMIT 1",
            (row[1],),
        ).fetchone()
        assert other is not None
        connection.execute(
            "UPDATE node_versions SET parent_node_id=? WHERE node_version_pk=?",
            (other[0], row[0]),
        )
        connection.commit()
    finally:
        connection.close()

    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_reference_mismatch"


def test_rejects_historical_node_version_coordinates_when_digest_is_recomputed(tmp_path):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    note = root / "nested" / "note.md"
    note.write_text("# Revised\n\nA second indexed generation.\n", encoding="utf-8")
    index_vault(root, tmp_path / "sidecar")
    inventory = _refresh_attestation(root, db_path, attestation)

    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(
            """
            SELECT node_version_pk, char_end FROM node_versions AS old
            WHERE version_no=1
              AND EXISTS (
                  SELECT 1 FROM node_versions AS newer
                  WHERE newer.node_pk=old.node_pk AND newer.version_no > old.version_no
              )
            ORDER BY node_version_pk LIMIT 1
            """
        ).fetchone()
        assert row is not None
        connection.execute(
            "UPDATE node_versions SET char_start=? WHERE node_version_pk=?",
            (row[1] + 1, row[0]),
        )
        connection.commit()
    finally:
        connection.close()

    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_span_mismatch"


def test_rejects_historical_parent_created_after_child_version(tmp_path):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    note = root / "nested" / "note.md"
    note.write_text(
        "# Заголовок\n\nТекст второго поколения.\n\n"
        "# Более поздний раздел\n\nПоздний текст.\n",
        encoding="utf-8",
    )
    index_vault(root, tmp_path / "sidecar")
    inventory = _refresh_attestation(root, db_path, attestation)

    connection = sqlite3.connect(db_path)
    try:
        child = connection.execute(
            """
            SELECT old.node_version_pk, old.generation, current.document_pk
            FROM node_versions AS old
            JOIN structural_nodes AS current ON current.node_pk=old.node_pk
            WHERE old.version_no=1 AND old.parent_node_id IS NOT NULL
              AND EXISTS (
                  SELECT 1 FROM node_versions AS newer
                  WHERE newer.node_pk=old.node_pk AND newer.version_no > old.version_no
              )
            ORDER BY old.node_version_pk
            LIMIT 1
            """
        ).fetchone()
        assert child is not None
        future_parent = connection.execute(
            """
            SELECT node_id FROM structural_nodes
            WHERE document_pk=? AND node_type='heading' AND created_generation > ?
            ORDER BY created_generation, node_pk
            LIMIT 1
            """,
            (child[2], child[1]),
        ).fetchone()
        assert future_parent is not None
        connection.execute(
            "UPDATE node_versions SET parent_node_id=? WHERE node_version_pk=?",
            (future_parent[0], child[0]),
        )
        connection.commit()
    finally:
        connection.close()

    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_generation_mismatch"


def test_rejects_historical_node_type_when_digest_is_recomputed(tmp_path):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    note = root / "nested" / "note.md"
    note.write_text("# Revised\n\nA second indexed generation.\n", encoding="utf-8")
    index_vault(root, tmp_path / "sidecar")
    inventory = _refresh_attestation(root, db_path, attestation)

    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(
            "SELECT node_version_pk FROM node_versions AS old "
            "WHERE version_no=1 "
            "AND EXISTS (SELECT 1 FROM node_versions AS newer "
            "WHERE newer.node_pk=old.node_pk AND newer.version_no > old.version_no) "
            "ORDER BY node_version_pk LIMIT 1"
        ).fetchone()
        assert row is not None
        connection.execute(
            "UPDATE node_versions SET node_type='not-an-e1-node-type' WHERE node_version_pk=?",
            (row[0],),
        )
        connection.commit()
    finally:
        connection.close()

    raw = db_path.read_bytes()
    attestation["database"]["sha256"] = _sha(raw)
    attestation["database"]["byte_size"] = len(raw)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_reference_mismatch"


def test_accepts_empty_content_span_list_for_node_without_own_spans():
    # A node may legitimately own no content spans. Empty lists remain valid;
    # only an individual zero-width span entry is rejected.
    verifier._validate_content_spans(
        "[]",
        {
            "char_start": 0,
            "char_end": 5,
            "byte_start": 0,
            "byte_end": 5,
        },
        coordinate_text="hello",
        base_char=0,
        base_byte=0,
        base_line=1,
    )


@pytest.mark.parametrize("mutation", ["out_of_node", "overlap", "reversed", "zero_width"])
def test_rejects_inconsistent_current_content_spans_after_digest_recompute(
    tmp_path, mutation
):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        candidates = connection.execute(
            """
            SELECT * FROM structural_nodes
            WHERE status IN ('active', 'ambiguous') AND stale_generation IS NULL
            ORDER BY node_pk
            """
        ).fetchall()
        selected = None
        spans = None
        for candidate in candidates:
            parsed = json.loads(candidate["content_spans_json"])
            if parsed and parsed[0]["char_end"] > parsed[0]["char_start"]:
                selected = dict(candidate)
                spans = parsed
                break
        assert selected is not None and spans
        first = dict(spans[0])
        if mutation == "out_of_node":
            first["char_start"] = selected["char_end"] + 1
            first["char_end"] = selected["char_end"] + 1
            first["byte_start"] = selected["byte_end"] + 1
            first["byte_end"] = selected["byte_end"] + 1
            spans = [first]
        elif mutation == "overlap":
            spans = [first, dict(first)]
        elif mutation == "reversed":
            first["char_start"] = first["char_end"] + 1
            first["byte_start"] = first["byte_end"] + 1
            spans = [first]
        else:
            # Empty half-open interval with the parser's former empty-line convention.
            first["char_end"] = first["char_start"]
            first["byte_end"] = first["byte_start"]
            first["line_end"] = first["line_start"] - 1
            spans = [first]
        encoded_spans = _canonical(spans).decode("utf-8")
        connection.execute(
            "UPDATE structural_nodes SET content_spans_json=? WHERE node_pk=?",
            (encoded_spans, selected["node_pk"]),
        )
        # Keep the node's latest version snapshot consistent so this test
        # reaches the content-span verifier rather than the earlier
        # current-vs-latest-version consistency guard.
        connection.execute(
            """
            UPDATE node_versions SET content_spans_json=?
            WHERE node_pk=? AND version_no=(
                SELECT MAX(version_no) FROM node_versions WHERE node_pk=?
            )
            """,
            (encoded_spans, selected["node_pk"], selected["node_pk"]),
        )
        connection.commit()
    finally:
        connection.close()

    inventory = _refresh_attestation(root, db_path, attestation)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_span_mismatch"


@pytest.mark.parametrize(
    "mutation", ["out_of_node", "overlap", "reversed", "zero_width", "raw_text_extent"]
)
def test_rejects_inconsistent_historical_content_spans_after_digest_recompute(
    tmp_path, mutation
):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    note = root / "nested" / "note.md"
    note.write_text(
        "# Заголовок\r\n\r\nИзменённый исторический текст 🧪.\r\n",
        encoding="utf-8",
    )
    index_vault(root, tmp_path / "sidecar")
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        candidates = connection.execute(
            """
            SELECT old.* FROM node_versions AS old
            WHERE old.version_no=1
              AND EXISTS (
                  SELECT 1 FROM node_versions AS newer
                  WHERE newer.node_pk=old.node_pk AND newer.version_no > old.version_no
              )
            ORDER BY old.node_version_pk
            """
        ).fetchall()
        selected = None
        spans = None
        for candidate in candidates:
            parsed = json.loads(candidate["content_spans_json"])
            if parsed and parsed[0]["char_end"] > parsed[0]["char_start"]:
                selected = dict(candidate)
                spans = parsed
                break
        assert selected is not None and spans
        first = dict(spans[0])
        if mutation == "out_of_node":
            first["char_start"] = selected["char_end"] + 1
            first["char_end"] = selected["char_end"] + 1
            first["byte_start"] = selected["byte_end"] + 1
            first["byte_end"] = selected["byte_end"] + 1
            spans = [first]
            connection.execute(
                "UPDATE node_versions SET content_spans_json=? WHERE node_version_pk=?",
                (_canonical(spans).decode("utf-8"), selected["node_version_pk"]),
            )
        elif mutation == "overlap":
            spans = [first, dict(first)]
            connection.execute(
                "UPDATE node_versions SET content_spans_json=? WHERE node_version_pk=?",
                (_canonical(spans).decode("utf-8"), selected["node_version_pk"]),
            )
        elif mutation == "reversed":
            first["char_start"] = first["char_end"] + 1
            first["byte_start"] = first["byte_end"] + 1
            connection.execute(
                "UPDATE node_versions SET content_spans_json=? WHERE node_version_pk=?",
                (_canonical([first]).decode("utf-8"), selected["node_version_pk"]),
            )
        elif mutation == "zero_width":
            first["char_end"] = first["char_start"]
            first["byte_end"] = first["byte_start"]
            first["line_end"] = first["line_start"] - 1
            connection.execute(
                "UPDATE node_versions SET content_spans_json=? WHERE node_version_pk=?",
                (_canonical([first]).decode("utf-8"), selected["node_version_pk"]),
            )
        else:
            connection.execute(
                "UPDATE node_versions SET char_end=char_end+1 WHERE node_version_pk=?",
                (selected["node_version_pk"],),
            )
        connection.commit()
    finally:
        connection.close()

    inventory = _refresh_attestation(root, db_path, attestation)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "node_span_mismatch"


def test_rejects_extra_schema_info_row_in_rebuilt_schema_after_digest_recompute(
    tmp_path,
):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("ALTER TABLE schema_info RENAME TO schema_info_original")
        # This preserves the column names and SQLite types but drops the
        # singleton primary-key/CHECK contract, allowing an extra row.
        connection.execute(
            "CREATE TABLE schema_info (singleton INTEGER, schema_version INTEGER NOT NULL)"
        )
        connection.execute(
            "INSERT INTO schema_info(singleton, schema_version) VALUES (1, 2), (2, 2)"
        )
        connection.execute("DROP TABLE schema_info_original")
        connection.commit()
    finally:
        connection.close()

    inventory = _refresh_attestation(root, db_path, attestation)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "schema_mismatch"


def test_rejects_extra_schema_info_row_even_when_singleton_is_unique(
    tmp_path,
):
    root, db_path, _inventory_bytes, attestation = _fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("ALTER TABLE schema_info RENAME TO schema_info_original")
        # A PRIMARY KEY prevents duplicate singleton values, but without the
        # accepted singleton CHECK another row can still be added and must not
        # be hidden by filtering WHERE singleton=1.
        connection.execute(
            "CREATE TABLE schema_info (singleton INTEGER PRIMARY KEY, schema_version INTEGER NOT NULL)"
        )
        connection.execute(
            "INSERT INTO schema_info(singleton, schema_version) VALUES (1, 2), (2, 2)"
        )
        connection.execute("DROP TABLE schema_info_original")
        connection.commit()
    finally:
        connection.close()

    inventory = _refresh_attestation(root, db_path, attestation)
    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)
    assert error.value.code == "schema_mismatch"


def _valid_database_variant(source: Path, destination: Path) -> tuple[str, str]:
    """Copy a valid E1 DB and change only unconsumed event timestamp metadata."""
    shutil.copy2(source, destination)
    connection = sqlite3.connect(destination)
    try:
        original = connection.execute(
            "SELECT created_at FROM node_match_events ORDER BY event_pk LIMIT 1"
        ).fetchone()[0]
        assert isinstance(original, str)
        replacement = "2099-12-31T23:59:59.000000+00:00"
        if replacement == original:
            replacement = "2099-12-30T23:59:59.000000+00:00"
        connection.execute(
            "UPDATE node_match_events SET created_at=? "
            "WHERE event_pk=(SELECT MIN(event_pk) FROM node_match_events)",
            (replacement,),
        )
        connection.commit()
        assert connection.execute(
            "SELECT created_at FROM node_match_events ORDER BY event_pk LIMIT 1"
        ).fetchone()[0] == replacement
    finally:
        connection.close()
    return original, replacement


def _attestation_for_database(attestation: dict, database_path: Path) -> dict:
    value = json.loads(json.dumps(attestation))
    raw = database_path.read_bytes()
    value["database"]["sha256"] = _sha(raw)
    value["database"]["byte_size"] = len(raw)
    return value


def test_fd_sqlite_uri_reads_the_hashed_database_when_path_names_valid_database_b(tmp_path):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    variant = tmp_path / "valid-database-b.sqlite3"
    timestamp_a, timestamp_b = _valid_database_variant(db_path, variant)

    # B is independently valid and differs only in an event timestamp that is
    # intentionally outside the verifier's semantic contract.
    report_b = _verify(
        root,
        variant,
        inventory,
        _attestation_for_database(attestation, variant),
    )
    assert report_b.database_sha256 == _sha(variant.read_bytes())

    hashed_path, digest, byte_size, signature, descriptor = verifier._database_bytes(db_path)
    connection = None
    backup = tmp_path / "database-a-held.sqlite3"
    try:
        assert hashed_path == db_path
        assert digest == attestation["database"]["sha256"]
        assert byte_size == db_path.stat().st_size

        os.replace(db_path, backup)
        os.replace(variant, db_path)

        # The mutable pathname now names valid DB B, but SQLite must follow the
        # still-open descriptor and therefore read the exact hashed DB A.
        connection = verifier._read_only_connection_for_descriptor(descriptor)
        actual = connection.execute(
            "SELECT created_at FROM node_match_events ORDER BY event_pk LIMIT 1"
        ).fetchone()[0]
        assert actual == timestamp_a
        assert actual != timestamp_b
        assert connection.in_transaction
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1

        # Even if query_only is disabled on this connection, URI mode=ro remains
        # an independent no-write boundary.
        connection.execute("PRAGMA query_only = OFF")
        with pytest.raises(sqlite3.OperationalError):
            connection.execute(
                "UPDATE node_match_events SET created_at='must-not-write'"
            )
    finally:
        if connection is not None:
            connection.close()
        db_path.unlink(missing_ok=True)
        os.replace(backup, db_path)
        os.close(descriptor)

    assert db_path.read_bytes() == _fixture_database_bytes(attestation, db_path)


def _fixture_database_bytes(attestation: dict, path: Path) -> bytes:
    """Return restored A bytes after asserting the original attested digest."""
    raw = path.read_bytes()
    assert _sha(raw) == attestation["database"]["sha256"]
    return raw


def test_verifier_fails_closed_when_database_path_is_rebound_after_hashing(
    tmp_path, monkeypatch
):
    root, db_path, inventory, attestation = _fixture(tmp_path)
    original_a = db_path.read_bytes()
    variant = tmp_path / "valid-database-b.sqlite3"
    _, _ = _valid_database_variant(db_path, variant)

    # Prove B is independently semantically valid, not a malformed decoy.
    _verify(
        root,
        variant,
        inventory,
        _attestation_for_database(attestation, variant),
    )

    original_consistency = verifier._verify_database_consistency
    backup = tmp_path / "database-a-held.sqlite3"

    def replace_path_after_hash(
        path_arg, database_descriptor, database_signature, source_root, source_files
    ):
        os.replace(path_arg, backup)
        os.replace(variant, path_arg)
        try:
            return original_consistency(
                path_arg,
                database_descriptor,
                database_signature,
                source_root,
                source_files,
            )
        finally:
            path_arg.unlink(missing_ok=True)
            os.replace(backup, path_arg)

    monkeypatch.setattr(
        verifier, "_verify_database_consistency", replace_path_after_hash
    )

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify(root, db_path, inventory, attestation)

    assert error.value.code == "database_invalid"
    assert error.value.__cause__ is None
    assert str(db_path) not in str(error.value)
    assert db_path.read_bytes() == original_a
