from __future__ import annotations

import hashlib
import json
import sqlite3

from sfra_indexer import connect_database, index_vault, parse_markdown, source_address_node_ids
from sfra_indexer.identity import deterministic_node_id


def open_db(index_result):
    connection = sqlite3.connect(index_result.database_path)
    connection.row_factory = sqlite3.Row
    return connection


def test_repeat_index_skips_unchanged_document_and_preserves_ids(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Section\n\nOriginal paragraph.\n", encoding="utf-8")

    first = index_vault(vault, tmp_path / "sidecar")
    with open_db(first) as connection:
        before = [
            tuple(row) for row in connection.execute(
                "SELECT local_key, node_id, content_hash, status FROM structural_nodes ORDER BY node_pk"
            )
        ]
        versions_before = connection.execute("SELECT COUNT(*) FROM node_versions").fetchone()[0]
        generation_before = connection.execute(
            "SELECT generation FROM documents WHERE source_path='note.md'"
        ).fetchone()[0]

    second = index_vault(vault, tmp_path / "sidecar")
    with open_db(second) as connection:
        after = [
            tuple(row) for row in connection.execute(
                "SELECT local_key, node_id, content_hash, status FROM structural_nodes ORDER BY node_pk"
            )
        ]
        versions_after = connection.execute("SELECT COUNT(*) FROM node_versions").fetchone()[0]
        generation_after = connection.execute(
            "SELECT generation FROM documents WHERE source_path='note.md'"
        ).fetchone()[0]

    assert first.documents_indexed == 1
    assert second.documents_indexed == 0
    assert second.documents_skipped == 1
    assert before == after
    assert versions_before == versions_after
    assert generation_before == generation_after == 1


def test_content_edit_keeps_node_id_and_creates_new_sha256_version(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    file = vault / "note.md"
    file.write_text("# Section\n\nOriginal paragraph.\n", encoding="utf-8")
    first = index_vault(vault, tmp_path / "sidecar")

    with open_db(first) as connection:
        previous = connection.execute(
            "SELECT node_pk, node_id, content_hash FROM structural_nodes WHERE node_type='paragraph'"
        ).fetchone()

    file.write_text("# Section\n\nEdited paragraph.\n", encoding="utf-8")
    second = index_vault(vault, tmp_path / "sidecar")
    with open_db(second) as connection:
        current = connection.execute(
            "SELECT node_pk, node_id, content_hash, status FROM structural_nodes "
            "WHERE node_type='paragraph' AND stale_generation IS NULL"
        ).fetchone()
        versions = connection.execute(
            "SELECT version_no, content_hash, raw_text FROM node_versions "
            "WHERE node_pk=? ORDER BY version_no",
            (previous["node_pk"],),
        ).fetchall()

    expected_hash = "sha256:" + hashlib.sha256(b"Edited paragraph.\n").hexdigest()
    assert current["node_id"] == previous["node_id"]
    assert current["content_hash"] == expected_hash
    assert current["content_hash"] != previous["content_hash"]
    assert current["status"] == "active"
    assert [row["version_no"] for row in versions] == [1, 2]
    assert versions[0]["content_hash"] == previous["content_hash"]
    assert versions[1]["content_hash"] == expected_hash
    assert versions[1]["raw_text"] == "Edited paragraph.\n"


def test_unique_heading_key_preserves_id_when_section_moves(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    file = vault / "note.md"
    file.write_text(
        "# Alpha\n\n## Moved\n\nBody text.\n\n# Beta\n\nOther text.\n",
        encoding="utf-8",
    )
    first = index_vault(vault, tmp_path / "sidecar")
    with open_db(first) as connection:
        moved_before = connection.execute(
            "SELECT node_pk, node_id FROM structural_nodes "
            "WHERE node_type='heading' AND heading_path_json LIKE '%Moved%' "
            "AND stale_generation IS NULL"
        ).fetchone()

    file.write_text(
        "# Alpha\n\n# Beta\n\nOther text.\n\n## Moved\n\nBody text.\n",
        encoding="utf-8",
    )
    second = index_vault(vault, tmp_path / "sidecar")
    with open_db(second) as connection:
        moved_after = connection.execute(
            """SELECT n.node_pk, n.node_id, p.node_type AS parent_type,
                      p.metadata_json AS parent_metadata
               FROM structural_nodes n
               LEFT JOIN structural_nodes p ON p.node_pk=n.parent_node_pk
               WHERE n.node_type='heading'
                 AND n.heading_path_json LIKE '%Moved%'
                 AND n.stale_generation IS NULL"""
        ).fetchone()
    assert moved_after["node_id"] == moved_before["node_id"]
    assert moved_after["parent_type"] == "heading"
    assert '"title":"Beta"' in moved_after["parent_metadata"]


def test_ambiguous_many_to_many_match_never_reuses_old_ids(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    file = vault / "note.md"
    file.write_text("# Section\n\nOld alpha.\n\nOld beta.\n", encoding="utf-8")
    first = index_vault(vault, tmp_path / "sidecar")
    with open_db(first) as connection:
        old_ids = {
            row["node_id"] for row in connection.execute(
                "SELECT node_id FROM structural_nodes WHERE node_type='paragraph' "
                "AND stale_generation IS NULL"
            )
        }

    file.write_text("# Section\n\nNew gamma.\n\nNew delta.\n", encoding="utf-8")
    second = index_vault(vault, tmp_path / "sidecar")
    with open_db(second) as connection:
        new_rows = connection.execute(
            "SELECT node_id, status FROM structural_nodes WHERE node_type='paragraph' "
            "AND stale_generation IS NULL"
        ).fetchall()
        old_rows = connection.execute(
            "SELECT node_id, status FROM structural_nodes WHERE node_type='paragraph' "
            "AND stale_generation IS NOT NULL"
        ).fetchall()
        ambiguous_events = connection.execute(
            "SELECT candidate_node_ids_json FROM node_match_events WHERE event_type='ambiguous'"
        ).fetchall()

    new_ids = {row["node_id"] for row in new_rows}
    assert len(new_ids) == 2
    assert new_ids.isdisjoint(old_ids)
    assert {row["status"] for row in new_rows} == {"ambiguous"}
    assert old_ids == {row["node_id"] for row in old_rows}
    assert {row["status"] for row in old_rows} == {"stale"}
    assert len(ambiguous_events) == 2
    for event in ambiguous_events:
        assert set(json.loads(event["candidate_node_ids_json"])) == old_ids


def test_deleted_node_is_stale_and_its_version_is_retained(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    file = vault / "note.md"
    file.write_text("# Section\n\nKeep this.\n\nRemove this.\n", encoding="utf-8")
    first = index_vault(vault, tmp_path / "sidecar")
    with open_db(first) as connection:
        deleted = connection.execute(
            "SELECT node_pk, node_id FROM structural_nodes WHERE node_type='paragraph' "
            "AND raw_text LIKE '%Remove this%'"
        ).fetchone()

    file.write_text("# Section\n\nKeep this.\n", encoding="utf-8")
    second = index_vault(vault, tmp_path / "sidecar")
    with open_db(second) as connection:
        old_node = connection.execute(
            "SELECT status, stale_generation FROM structural_nodes WHERE node_pk=?",
            (deleted["node_pk"],),
        ).fetchone()
        old_versions = connection.execute(
            "SELECT COUNT(*) FROM node_versions WHERE node_pk=?",
            (deleted["node_pk"],),
        ).fetchone()[0]
    assert old_node["status"] == "stale"
    assert old_node["stale_generation"] == 2
    assert old_versions == 1


def test_only_changed_file_is_reindexed_and_removed_file_is_retained_as_deleted(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    one = vault / "one.md"
    two = vault / "two.md"
    one.write_text("first file\n", encoding="utf-8")
    two.write_text("second file\n", encoding="utf-8")

    first = index_vault(vault, tmp_path / "sidecar")
    with open_db(first) as connection:
        stable_two = connection.execute(
            "SELECT node_id FROM structural_nodes WHERE document_pk=("
            "SELECT document_pk FROM documents WHERE source_path='two.md') "
            "AND node_type='paragraph'"
        ).fetchone()[0]

    one.write_text("edited first file\n", encoding="utf-8")
    second = index_vault(vault, tmp_path / "sidecar")
    assert second.documents_seen == 2
    assert second.documents_indexed == 1
    assert second.documents_skipped == 1

    with open_db(second) as connection:
        stable_two_after = connection.execute(
            "SELECT node_id FROM structural_nodes WHERE document_pk=("
            "SELECT document_pk FROM documents WHERE source_path='two.md') "
            "AND node_type='paragraph' AND stale_generation IS NULL"
        ).fetchone()[0]
    assert stable_two == stable_two_after

    two.unlink()
    third = index_vault(vault, tmp_path / "sidecar")
    with open_db(third) as connection:
        deleted_doc = connection.execute(
            "SELECT status FROM documents WHERE source_path='two.md'"
        ).fetchone()[0]
        stale_count = connection.execute(
            "SELECT COUNT(*) FROM structural_nodes WHERE document_pk=("
            "SELECT document_pk FROM documents WHERE source_path='two.md') "
            "AND status='stale'"
        ).fetchone()[0]
    assert deleted_doc == "deleted"
    assert stale_count > 0


def test_stage_b_database_migrates_and_seeds_ids_hashes_and_version_one(tmp_path):
    db = tmp_path / "legacy.sqlite3"
    source = "# Legacy\n\nLegacy body.\n"
    spans = json.dumps([{
        "line_start": 1, "line_end": 3, "char_start": 0,
        "char_end": len(source), "byte_start": 0,
        "byte_end": len(source.encode("utf-8"))
    }])
    connection = sqlite3.connect(db)
    connection.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE schema_info(singleton INTEGER PRIMARY KEY, schema_version INTEGER NOT NULL);
        INSERT INTO schema_info VALUES (1, 1);
        CREATE TABLE documents(
            document_pk INTEGER PRIMARY KEY, source_path TEXT NOT NULL UNIQUE,
            source_size_bytes INTEGER NOT NULL, parser_name TEXT NOT NULL,
            parser_version TEXT NOT NULL, indexed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE structural_nodes(
            node_pk INTEGER PRIMARY KEY,
            document_pk INTEGER NOT NULL REFERENCES documents(document_pk) ON DELETE CASCADE,
            local_key TEXT NOT NULL, node_id TEXT,
            parent_node_pk INTEGER REFERENCES structural_nodes(node_pk) ON DELETE CASCADE,
            node_type TEXT NOT NULL, heading_path_json TEXT NOT NULL,
            line_start INTEGER NOT NULL, line_end INTEGER NOT NULL,
            char_start INTEGER NOT NULL, char_end INTEGER NOT NULL,
            byte_start INTEGER NOT NULL, byte_end INTEGER NOT NULL,
            content_spans_json TEXT NOT NULL, raw_text TEXT NOT NULL,
            metadata_json TEXT NOT NULL, warnings_json TEXT NOT NULL,
            UNIQUE(document_pk, local_key)
        );
        CREATE TABLE passages(
            passage_pk INTEGER PRIMARY KEY,
            document_pk INTEGER NOT NULL REFERENCES documents(document_pk) ON DELETE CASCADE,
            owner_node_pk INTEGER NOT NULL REFERENCES structural_nodes(node_pk) ON DELETE CASCADE,
            passage_key TEXT NOT NULL, ordinal INTEGER NOT NULL,
            line_start INTEGER NOT NULL, line_end INTEGER NOT NULL,
            char_start INTEGER NOT NULL, char_end INTEGER NOT NULL,
            byte_start INTEGER NOT NULL, byte_end INTEGER NOT NULL,
            raw_text TEXT NOT NULL, context_text TEXT NOT NULL,
            context_spans_json TEXT NOT NULL, estimated_words INTEGER NOT NULL,
            warnings_json TEXT NOT NULL, UNIQUE(document_pk, passage_key)
        );
    """)
    connection.execute(
        "INSERT INTO documents(document_pk, source_path, source_size_bytes, parser_name, parser_version) "
        "VALUES (1, 'legacy.md', ?, 'markdown-it-py', '4.2.0')",
        (len(source.encode("utf-8")),),
    )
    connection.execute(
        """INSERT INTO structural_nodes(
            node_pk, document_pk, local_key, node_id, parent_node_pk, node_type,
            heading_path_json, line_start, line_end, char_start, char_end,
            byte_start, byte_end, content_spans_json, raw_text, metadata_json,
            warnings_json
        ) VALUES (1, 1, 'root', NULL, NULL, 'document', '[]', 1, 3, 0, ?, 0, ?, ?, ?, '{}', '[]')""",
        (len(source), len(source.encode("utf-8")), spans, source),
    )
    connection.execute(
        """INSERT INTO structural_nodes(
            node_pk, document_pk, local_key, node_id, parent_node_pk, node_type,
            heading_path_json, line_start, line_end, char_start, char_end,
            byte_start, byte_end, content_spans_json, raw_text, metadata_json,
            warnings_json
        ) VALUES (2, 1, 'n000001', NULL, 1, 'paragraph', '[]', 3, 3, 10, ?, 10, ?, ?, 'Legacy body.\n', '{}', '[]')""",
        (len(source), len(source.encode("utf-8")), spans),
    )
    connection.commit()
    connection.close()

    migrated = connect_database(db)
    try:
        rows = migrated.execute(
            "SELECT node_id, content_hash FROM structural_nodes ORDER BY node_pk"
        ).fetchall()
        assert all(row["node_id"].startswith("node_") for row in rows)
        assert rows[1]["content_hash"] == "sha256:" + hashlib.sha256(
            b"Legacy body.\n"
        ).hexdigest()
        assert migrated.execute(
            "SELECT COUNT(*) FROM node_versions"
        ).fetchone()[0] == 2
        assert migrated.execute(
            "SELECT source_sha256 FROM documents WHERE source_path='legacy.md'"
        ).fetchone()[0] == "sha256:" + hashlib.sha256(source.encode("utf-8")).hexdigest()
        assert migrated.execute(
            "SELECT schema_version FROM schema_info WHERE singleton=1"
        ).fetchone()[0] == 2
    finally:
        migrated.close()



def test_parent_context_resolves_duplicate_heading_key_without_false_ambiguity(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    file = vault / "note.md"
    source_before = "\n".join([
        "# Alpha",
        "",
        "## Repeated",
        "Old body A.",
        "",
        "# Beta",
        "",
    ])
    file.write_text(source_before, encoding="utf-8")
    first = index_vault(vault, tmp_path / "sidecar")
    with open_db(first) as connection:
        old_id = connection.execute(
            "SELECT node_id FROM structural_nodes WHERE node_type='heading' "
            "AND metadata_json LIKE '%Repeated%' AND stale_generation IS NULL"
        ).fetchone()[0]

    source_after = "\n".join([
        "# Alpha",
        "",
        "## Repeated",
        "Changed body A.",
        "",
        "# Beta",
        "",
        "## Repeated",
        "New body B.",
        "",
    ])
    file.write_text(source_after, encoding="utf-8")
    second = index_vault(vault, tmp_path / "sidecar")
    with open_db(second) as connection:
        current = connection.execute(
            "SELECT node_id, status FROM structural_nodes WHERE node_type='heading' "
            "AND metadata_json LIKE '%Repeated%' AND stale_generation IS NULL"
        ).fetchall()
        ambiguity_events = connection.execute(
            "SELECT COUNT(*) FROM node_match_events WHERE event_type='ambiguous'"
        ).fetchone()[0]

    assert len(current) == 2, [dict(row) for row in current]
    assert sum(row["node_id"] == old_id for row in current) == 1
    assert {row["status"] for row in current} == {"active"}
    assert ambiguity_events == 0



def _node_address_rows(index_result):
    with open_db(index_result) as connection:
        return [
            tuple(row)
            for row in connection.execute(
                """
                SELECT d.source_path, n.node_id, n.node_type, n.content_hash,
                       n.line_start, n.line_end, n.char_start, n.char_end,
                       n.byte_start, n.byte_end
                FROM structural_nodes AS n
                JOIN documents AS d ON d.document_pk = n.document_pk
                WHERE n.stale_generation IS NULL
                ORDER BY d.source_path, n.char_start, n.node_type
                """
            )
        ]


def test_source_address_strategy_is_stable_across_independent_empty_indexes(tmp_path):
    vault = tmp_path / "vault"
    nested = vault / "Персонажи"
    nested.mkdir(parents=True)
    (nested / "Ариана.md").write_text(
        "# Ариана\n\nПервое описание.\n\n## Голос\nСпокойный.\n",
        encoding="utf-8",
    )
    source_identity = "github:yeatu/obsidianGP@main:ГП"

    first = index_vault(
        vault,
        tmp_path / "runner-one",
        node_id_strategy="source-address-v1",
        source_identity=source_identity,
    )
    second = index_vault(
        vault,
        tmp_path / "runner-two",
        node_id_strategy="source-address-v1",
        source_identity=source_identity,
    )

    first_rows = _node_address_rows(first)
    second_rows = _node_address_rows(second)
    assert first_rows == second_rows
    assert first_rows
    assert all(row[1].startswith("node_") for row in first_rows)

    isolated = index_vault(
        vault,
        tmp_path / "different-source-identity",
        node_id_strategy="source-address-v1",
        source_identity="github:another/repository@main:ГП",
    )
    isolated_rows = _node_address_rows(isolated)
    assert [row[0] for row in first_rows] == [row[0] for row in isolated_rows]
    assert [row[2:] for row in first_rows] == [row[2:] for row in isolated_rows]
    assert {row[1] for row in first_rows}.isdisjoint({row[1] for row in isolated_rows})


def test_source_address_change_fails_closed_for_old_node_id_and_hash(tmp_path):
    from sfra_indexer import NodeLookupStatus, get_node_by_id

    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "note.md"
    note.write_text("# Header\n\nOriginal paragraph.\n", encoding="utf-8")
    source_identity = "github:yeatu/obsidianGP@main:ГП"

    first = index_vault(
        vault,
        tmp_path / "runner-one",
        node_id_strategy="source-address-v1",
        source_identity=source_identity,
    )
    with open_db(first) as connection:
        old = connection.execute(
            """
            SELECT node_id, content_hash, source_path
            FROM structural_nodes
            JOIN documents USING(document_pk)
            WHERE node_type = 'paragraph' AND stale_generation IS NULL
            """
        ).fetchone()
    assert old is not None

    note.write_text("# Header\n\nReplaced paragraph.\n", encoding="utf-8")
    second = index_vault(
        vault,
        tmp_path / "runner-two",
        node_id_strategy="source-address-v1",
        source_identity=source_identity,
    )
    with open_db(second) as connection:
        current = connection.execute(
            """
            SELECT node_id, content_hash
            FROM structural_nodes
            WHERE node_type = 'paragraph' AND stale_generation IS NULL
            """
        ).fetchone()
    assert current is not None
    assert current["node_id"] != old["node_id"]
    assert current["content_hash"] != old["content_hash"]

    current_lookup = get_node_by_id(
        second.database_path,
        current["node_id"],
        current["content_hash"],
        vault,
    )
    assert current_lookup.status is NodeLookupStatus.OK
    assert current_lookup.node is not None
    assert current_lookup.node.raw_text == "Replaced paragraph.\n"

    lookup = get_node_by_id(
        second.database_path,
        old["node_id"],
        old["content_hash"],
        vault,
    )
    assert lookup.status is NodeLookupStatus.NOT_FOUND
    assert lookup.node is None


def test_source_address_mode_rejects_an_existing_incremental_index(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("A stable paragraph.\n", encoding="utf-8")
    index_dir = tmp_path / "sidecar"
    index_vault(vault, index_dir)

    import pytest
    with pytest.raises(ValueError, match="fresh E1 index"):
        index_vault(
            vault,
            index_dir,
            node_id_strategy="source-address-v1",
            source_identity="github:yeatu/obsidianGP@main:ГП",
        )


def test_default_e1_mode_keeps_independent_uuid4_identity_behavior(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Header\n\nDefault mode paragraph.\n", encoding="utf-8")

    first = index_vault(vault, tmp_path / "default-one")
    second = index_vault(vault, tmp_path / "default-two")
    first_ids = {row[1] for row in _node_address_rows(first)}
    second_ids = {row[1] for row in _node_address_rows(second)}

    assert first_ids
    assert second_ids
    assert first_ids.isdisjoint(second_ids)



def test_source_address_id_does_not_cascade_after_unrelated_tail_edit(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "note.md"
    source_identity = "github:yeatu/obsidianGP@main:ГП"
    note.write_text("# Header\n\nStable paragraph.\n\nTail text one.\n", encoding="utf-8")
    first = index_vault(vault, tmp_path / "runner-one", node_id_strategy="source-address-v1", source_identity=source_identity)
    with open_db(first) as connection:
        original = connection.execute(
            "SELECT node_id, content_hash, line_start, byte_start FROM structural_nodes "
            "WHERE node_type='paragraph' AND raw_text=? AND stale_generation IS NULL",
            ("Stable paragraph.\n",),
        ).fetchone()
    assert original is not None
    note.write_text("# Header\n\nStable paragraph.\n\nA much longer changed tail.\n", encoding="utf-8")
    second = index_vault(vault, tmp_path / "runner-two", node_id_strategy="source-address-v1", source_identity=source_identity)
    with open_db(second) as connection:
        unchanged = connection.execute(
            "SELECT node_id, content_hash, line_start, byte_start FROM structural_nodes "
            "WHERE node_type='paragraph' AND raw_text=? AND stale_generation IS NULL",
            ("Stable paragraph.\n",),
        ).fetchone()
    assert unchanged is not None
    assert tuple(unchanged) == tuple(original)


def test_source_address_id_changes_when_an_unchanged_fragment_moves(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "note.md"
    source_identity = "github:yeatu/obsidianGP@main:ГП"
    note.write_text("# Header\n\nTarget paragraph.\n", encoding="utf-8")
    first = index_vault(vault, tmp_path / "runner-one", node_id_strategy="source-address-v1", source_identity=source_identity)
    with open_db(first) as connection:
        original = connection.execute(
            "SELECT node_id, content_hash, line_start, byte_start FROM structural_nodes "
            "WHERE node_type='paragraph' AND raw_text=? AND stale_generation IS NULL",
            ("Target paragraph.\n",),
        ).fetchone()
    note.write_text("# Header\n\nInserted paragraph.\n\nTarget paragraph.\n", encoding="utf-8")
    second = index_vault(vault, tmp_path / "runner-two", node_id_strategy="source-address-v1", source_identity=source_identity)
    with open_db(second) as connection:
        moved = connection.execute(
            "SELECT node_id, content_hash, line_start, byte_start FROM structural_nodes "
            "WHERE node_type='paragraph' AND raw_text=? AND stale_generation IS NULL",
            ("Target paragraph.\n",),
        ).fetchone()
    assert original is not None and moved is not None
    assert original["content_hash"] == moved["content_hash"]
    assert original["node_id"] != moved["node_id"]
    assert original["line_start"] != moved["line_start"]
    assert original["byte_start"] != moved["byte_start"]



def test_source_address_save_api_rejects_any_existing_incremental_database(tmp_path):
    import pytest
    from sfra_indexer import parse_markdown, save_parsed_document

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "existing.md").write_text("Existing UUID-backed content.\n", encoding="utf-8")
    index_dir = tmp_path / "mixed-index"
    index_vault(vault, index_dir)

    connection = connect_database(index_dir / "structure.sqlite3")
    try:
        parsed = parse_markdown("New source-address content.\n", "new.md")
        with pytest.raises(ValueError, match="fresh E1 index"):
            save_parsed_document(
                connection,
                parsed,
                node_id_strategy="source-address-v1",
                source_identity="github:yeatu/obsidianGP@main:ГП",
            )
        document_paths = [
            row[0] for row in connection.execute(
                "SELECT source_path FROM documents ORDER BY source_path"
            ).fetchall()
        ]
        assert document_paths == ["existing.md"]
    finally:
        connection.close()



def test_source_address_ids_disambiguate_repeated_identical_fragments_by_span(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text(
        "# Header\n\nRepeated source fragment.\n\nRepeated source fragment.\n",
        encoding="utf-8",
    )
    result = index_vault(
        vault,
        tmp_path / "source-address-index",
        node_id_strategy="source-address-v1",
        source_identity="github:yeatu/obsidianGP@main:ГП",
    )
    with open_db(result) as connection:
        rows = connection.execute(
            "SELECT node_id, content_hash, line_start, byte_start FROM structural_nodes "
            "WHERE node_type='paragraph' AND raw_text=? AND stale_generation IS NULL "
            "ORDER BY line_start",
            ("Repeated source fragment.\n",),
        ).fetchall()
    assert len(rows) == 2
    assert rows[0]["content_hash"] == rows[1]["content_hash"]
    assert rows[0]["node_id"] != rows[1]["node_id"]
    assert rows[0]["line_start"] != rows[1]["line_start"]
    assert rows[0]["byte_start"] != rows[1]["byte_start"]
    assert all(len(row["node_id"]) == 69 for row in rows)


def test_source_address_strategy_indexes_multiple_documents_in_one_fresh_index(tmp_path):
    vault = tmp_path / "vault"
    nested = vault / "nested"
    nested.mkdir(parents=True)
    (vault / "first.md").write_text(
        "# First\n\nFirst source paragraph.\n", encoding="utf-8"
    )
    (nested / "second.md").write_text(
        "# Second\n\nSecond source paragraph.\n", encoding="utf-8"
    )
    source_identity = "github:yeatu/obsidianGP@main:ГП"

    first = index_vault(
        vault,
        tmp_path / "runner-one",
        node_id_strategy="source-address-v1",
        source_identity=source_identity,
    )
    second = index_vault(
        vault,
        tmp_path / "runner-two",
        node_id_strategy="source-address-v1",
        source_identity=source_identity,
    )

    assert first.documents_seen == 2
    assert first.documents_indexed == 2
    assert first.documents_skipped == 0
    assert second.documents_indexed == 2
    assert _node_address_rows(first) == _node_address_rows(second)

    with open_db(first) as connection:
        paths = [
            row[0] for row in connection.execute(
                "SELECT source_path FROM documents ORDER BY source_path"
            ).fetchall()
        ]
        node_ids = [
            row[0] for row in connection.execute(
                "SELECT node_id FROM structural_nodes"
            ).fetchall()
        ]
    assert paths == ["first.md", "nested/second.md"]
    assert len(node_ids) == len(set(node_ids))



def test_source_address_ids_disambiguate_compact_nested_list_nodes(tmp_path):
    source = (
        "# Судебная власть\n\n"
        "- - **Высокий суд** рассматривает сложные гражданские дела\n"
        "\t- Королевская скамья\n"
        "\t- Канцлерское отделение\n"
        "\t- Семейное отделение\n"
        "- **Апелляционный суд** рассматривает апелляции\n"
        "\t- Гражданское отделение\n"
        "\t- Уголовное отделение\n"
        "\t\t- - **Уголовные дела** возбуждаются от имени Короны\n"
    )
    source_identity = "github:yeatu/obsidianGP@main:ГП"

    first_document = parse_markdown(source, "nested-lists.md")
    second_document = parse_markdown(source, "nested-lists.md")
    first_nodes = list(first_document.iter_nodes())
    second_nodes = list(second_document.iter_nodes())
    base_ids = [
        deterministic_node_id(source_identity, node)
        for node in first_nodes
    ]
    base_counts = {base_id: base_ids.count(base_id) for base_id in set(base_ids)}
    assert any(count > 1 for count in base_counts.values()), (
        "fixture must reproduce repeated source-address-v1 base addresses"
    )

    first_ids = source_address_node_ids(source_identity, first_document)
    second_ids = source_address_node_ids(source_identity, second_document)
    assert len(first_ids) == len(first_nodes)
    assert len(set(first_ids.values())) == len(first_ids)
    assert first_ids == second_ids

    for node, base_id in zip(first_nodes, base_ids):
        if base_counts[base_id] == 1:
            assert first_ids[node.local_key] == base_id
        else:
            assert first_ids[node.local_key] != base_id


def test_source_address_collision_resolution_does_not_renumber_unrelated_nodes(tmp_path):
    source_identity = "github:yeatu/obsidianGP@main:ГП"
    first_source = (
        "# Header\n\n"
        "Stable paragraph.\n\n"
        "- - Nested item\n"
        "\t- Child item\n"
        "\t- Another child\n"
        "\n"
        "Tail paragraph.\n"
    )
    second_source = first_source.replace(
        "Tail paragraph.", "An unrelated longer tail paragraph."
    )
    first_document = parse_markdown(first_source, "stable.md")
    second_document = parse_markdown(second_source, "stable.md")
    first_ids = source_address_node_ids(source_identity, first_document)
    second_ids = source_address_node_ids(source_identity, second_document)

    first_stable = next(
        node for node in first_document.iter_nodes()
        if node.node_type == "paragraph" and node.raw_text == "Stable paragraph.\n"
    )
    second_stable = next(
        node for node in second_document.iter_nodes()
        if node.node_type == "paragraph" and node.raw_text == "Stable paragraph.\n"
    )
    assert first_ids[first_stable.local_key] == second_ids[second_stable.local_key]

    first_base_ids = [
        deterministic_node_id(source_identity, node)
        for node in first_document.iter_nodes()
    ]
    first_counts = {base_id: first_base_ids.count(base_id) for base_id in set(first_base_ids)}
    first_by_key = {
        node.local_key: deterministic_node_id(source_identity, node)
        for node in first_document.iter_nodes()
    }
    for node in first_document.iter_nodes():
        if first_counts[first_by_key[node.local_key]] == 1:
            assert first_ids[node.local_key] == first_by_key[node.local_key]


def test_source_address_state_verifier_reconstructs_collision_aware_tree(tmp_path):
    from sfra_indexer.state import create_state_snapshot, verify_state_directory

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "nested.md").write_text(
        "# Nested\n\n"
        "- - **Outer item**\n"
        "\t- First child\n"
        "\t- Second child\n"
        "\t\t- - **Nested compact item**\n",
        encoding="utf-8",
    )
    identity = "github:yeatu/obsidianGP@main:ГП"
    indexed = index_vault(
        vault,
        tmp_path / "index",
        node_id_strategy="source-address-v1",
        source_identity=identity,
    )
    state_dir = tmp_path / "state"
    manifest = create_state_snapshot(
        indexed.database_path,
        state_dir,
        source_repository="yeatu/obsidianGP",
        vault_ref="main",
        vault_commit_sha="8afb6deb5b1879abda26698d59614f46e1e0b248",
        workflow_run_id="nested-list-state-test",
        node_id_strategy="source-address-v1",
        node_id_source_identity=identity,
    )
    assert verify_state_directory(state_dir) == manifest
