from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from sfra_indexer import (
    StateError,
    connect_database,
    create_state_snapshot,
    index_vault,
    verify_state_directory,
)


def _indexed_database(tmp_path, *, node_id_strategy=None, source_identity=None):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text(
        "# Profile\n\nStable paragraph.\n",
        encoding="utf-8",
    )
    options = {}
    if node_id_strategy is not None:
        options["node_id_strategy"] = node_id_strategy
    if source_identity is not None:
        options["source_identity"] = source_identity
    result = index_vault(vault, tmp_path / "working-index", **options)
    return result.database_path


def test_snapshot_manifest_and_database_are_verified(tmp_path):
    source_db = _indexed_database(tmp_path)
    state_dir = tmp_path / "state-repository"

    manifest = create_state_snapshot(
        source_db,
        state_dir,
        source_repository="yeatu/obsidianGP",
        vault_ref="executor-1/sfra-indexer-session-1",
        vault_commit_sha="a" * 40,
        workflow_run_id=42,
    )

    assert manifest["format_version"] == 1
    assert manifest["database"] == "state/structure.sqlite3"
    assert manifest["database_sha256"].startswith("sha256:")
    assert manifest["sqlite_schema_version"] == 2
    assert manifest["workflow_run_id"] == "42"
    assert manifest["vault_ref"] == "executor-1/sfra-indexer-session-1"
    assert manifest["vault_commit_sha"] == "a" * 40
    assert manifest["source_branch"] == manifest["vault_ref"]
    assert manifest["source_commit"] == manifest["vault_commit_sha"]
    assert verify_state_directory(state_dir) == manifest

    snapshot = sqlite3.connect(state_dir / "state/structure.sqlite3")
    try:
        assert snapshot.execute("SELECT COUNT(*) FROM structural_nodes").fetchone()[0] > 0
    finally:
        snapshot.close()


def test_manifest_hash_mismatch_is_rejected_before_restore(tmp_path):
    source_db = _indexed_database(tmp_path)
    state_dir = tmp_path / "state-repository"
    create_state_snapshot(
        source_db,
        state_dir,
        source_repository="yeatu/obsidianGP",
        vault_ref="executor-1/sfra-indexer-session-1",
        vault_commit_sha="a" * 40,
        workflow_run_id="test",
    )

    manifest_path = state_dir / "state/manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["database_sha256"] = "sha256:" + ("0" * 64)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(StateError, match="SHA-256 mismatch"):
        verify_state_directory(state_dir)


def test_sqlite_corruption_is_rejected_even_when_manifest_hash_matches(tmp_path):
    source_db = _indexed_database(tmp_path)
    state_dir = tmp_path / "state-repository"
    create_state_snapshot(
        source_db,
        state_dir,
        source_repository="yeatu/obsidianGP",
        vault_ref="executor-1/sfra-indexer-session-1",
        vault_commit_sha="a" * 40,
        workflow_run_id="test",
    )

    database_path = state_dir / "state/structure.sqlite3"
    database_path.write_bytes(b"not a SQLite database")
    manifest_path = state_dir / "state/manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["database_sha256"] = "sha256:" + hashlib.sha256(
        database_path.read_bytes()
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(StateError, match="integrity/schema inspection failed"):
        verify_state_directory(state_dir)


def test_backup_api_captures_committed_wal_data(tmp_path):
    source_db = _indexed_database(tmp_path)
    connection = connect_database(source_db)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE backup_probe (value TEXT NOT NULL)")
        connection.execute("INSERT INTO backup_probe(value) VALUES ('committed in WAL')")
        connection.commit()

        state_dir = tmp_path / "state-repository"
        create_state_snapshot(
            source_db,
            state_dir,
            source_repository="yeatu/obsidianGP",
            vault_ref="executor-1/sfra-indexer-session-1",
            vault_commit_sha="c" * 40,
            workflow_run_id="wal-test",
        )

        snapshot = sqlite3.connect(state_dir / "state/structure.sqlite3")
        try:
            value = snapshot.execute("SELECT value FROM backup_probe").fetchone()[0]
        finally:
            snapshot.close()
        assert value == "committed in WAL"
    finally:
        connection.close()


def test_missing_state_is_not_treated_as_an_empty_database(tmp_path):
    with pytest.raises(StateError, match="incomplete"):
        verify_state_directory(tmp_path / "missing-state")


def test_legacy_manifest_source_branch_aliases_remain_readable(tmp_path):
    source_db = _indexed_database(tmp_path)
    state_dir = tmp_path / "state-repository"
    create_state_snapshot(
        source_db,
        state_dir,
        source_repository="yeatu/obsidianGP",
        vault_ref="executor-1/sfra-indexer-session-1",
        vault_commit_sha="b" * 40,
        workflow_run_id="legacy",
    )

    manifest_path = state_dir / "state/manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("vault_ref")
    manifest.pop("vault_commit_sha")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    verified = verify_state_directory(state_dir)
    assert verified["source_branch"] == "executor-1/sfra-indexer-session-1"
    assert verified["source_commit"] == "b" * 40



def test_source_address_node_id_strategy_and_namespace_are_attested_in_manifest(tmp_path):
    source_identity = "github:yeatu/obsidianGP@main:ГП"
    source_db = _indexed_database(
        tmp_path,
        node_id_strategy="source-address-v1",
        source_identity=source_identity,
    )
    state_dir = tmp_path / "source-address-state"
    manifest = create_state_snapshot(
        source_db,
        state_dir,
        source_repository="yeatu/obsidianGP",
        vault_ref="main",
        vault_commit_sha="d" * 40,
        workflow_run_id="source-address-test",
        node_id_strategy="source-address-v1",
        node_id_source_identity=source_identity,
    )
    assert manifest["node_id_strategy"] == "source-address-v1"
    assert manifest["node_id_source_identity"] == source_identity
    assert verify_state_directory(state_dir) == manifest

    # The manifest namespace is part of the logical ID derivation, not a free label.
    manifest_path = state_dir / "state/manifest.json"
    wrong_namespace = dict(manifest)
    wrong_namespace["node_id_source_identity"] = "github:another/repository@main:ГП"
    manifest_path.write_text(json.dumps(wrong_namespace), encoding="utf-8")
    with pytest.raises(StateError, match="does not match its source address and manifest namespace"):
        verify_state_directory(state_dir)

    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    # A manifest cannot relabel a deterministic-ID snapshot as incremental UUID4.
    manifest_path = state_dir / "state/manifest.json"
    relabelled = dict(manifest)
    relabelled["node_id_strategy"] = "incremental-uuid4-v1"
    relabelled.pop("node_id_source_identity")
    manifest_path.write_text(json.dumps(relabelled), encoding="utf-8")
    with pytest.raises(StateError, match="does not match manifest Node ID strategy"):
        verify_state_directory(state_dir)


def test_state_snapshot_rejects_node_id_strategy_mismatch_before_publication(tmp_path):
    source_db = _indexed_database(tmp_path)
    with pytest.raises(StateError, match="does not match manifest Node ID strategy"):
        create_state_snapshot(
            source_db,
            tmp_path / "mismatched-source-address-state",
            source_repository="yeatu/obsidianGP",
            vault_ref="main",
            vault_commit_sha="f" * 40,
            workflow_run_id="wrong-strategy",
            node_id_strategy="source-address-v1",
            node_id_source_identity="github:yeatu/obsidianGP@main:ГП",
        )

def test_source_address_strategy_requires_its_namespace_in_state_manifest(tmp_path):
    source_db = _indexed_database(tmp_path)
    with pytest.raises(StateError, match="source identity"):
        create_state_snapshot(
            source_db,
            tmp_path / "invalid-source-address-state",
            source_repository="yeatu/obsidianGP",
            vault_ref="main",
            vault_commit_sha="e" * 40,
            workflow_run_id="missing-source-identity",
            node_id_strategy="source-address-v1",
        )
