import os
import sqlite3
import stat
import tempfile
import time
import unittest
from pathlib import Path

from github_gateway.gateway import SQLiteStore


class StoreLeaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = Path(self.temp.name) / "store.sqlite3"
        self.store = SQLiteStore(self.database)

    def tearDown(self):
        self.temp.cleanup()

    def test_expired_lease_can_be_taken_over_and_old_owner_is_fenced(self):
        self.assertTrue(self.store.acquire_lease("fp", "old-owner", 10.0, 11.0))
        self.assertTrue(self.store.acquire_lease("fp", "new-owner", 12.0, 20.0))
        self.assertFalse(
            self.store.publish_cache(
                fingerprint="fp",
                owner_token="old-owner",
                now=13.0,
                body={"owner": "old"},
                status_code=200,
                etag=None,
                last_modified=None,
                fetched_at=13.0,
                expires_at=30.0,
                resource_type="pull_request",
                resource_id="repo#1",
                head_sha=None,
                base_sha=None,
                upstream_request_id=None,
            )
        )
        self.assertTrue(
            self.store.publish_cache(
                fingerprint="fp",
                owner_token="new-owner",
                now=13.0,
                body={"owner": "new"},
                status_code=200,
                etag=None,
                last_modified=None,
                fetched_at=13.0,
                expires_at=30.0,
                resource_type="pull_request",
                resource_id="repo#1",
                head_sha=None,
                base_sha=None,
                upstream_request_id=None,
            )
        )
        self.assertEqual(self.store.get_cache("fp")["body"], {"owner": "new"})

    def test_expired_owner_cannot_renew_or_publish_with_same_token(self):
        self.assertTrue(self.store.acquire_lease("expired-fp", "same-owner", 10.0, 11.0))
        self.assertFalse(
            self.store.renew_lease("expired-fp", "same-owner", 12.0, 30.0)
        )
        self.assertFalse(
            self.store.publish_cache(
                fingerprint="expired-fp",
                owner_token="same-owner",
                now=12.0,
                body={"owner": "expired"},
                status_code=200,
                etag=None,
                last_modified=None,
                fetched_at=12.0,
                expires_at=42.0,
                resource_type="pull_request",
                resource_id="repo#1",
                head_sha=None,
                base_sha=None,
                upstream_request_id=None,
            )
        )
        self.assertIsNone(self.store.get_cache("expired-fp"))

    def test_cache_circuit_and_lease_state_survive_store_reopen(self):
        now = 1000.0
        self.assertTrue(self.store.acquire_lease("cache-fp", "cache-owner", now, now + 10))
        self.assertTrue(
            self.store.publish_cache(
                fingerprint="cache-fp",
                owner_token="cache-owner",
                now=now + 1,
                body={"number": 781},
                status_code=200,
                etag='"v1"',
                last_modified=None,
                fetched_at=now + 1,
                expires_at=now + 31,
                resource_type="pull_request",
                resource_id="yeatu/obsidianGP#781",
                head_sha=None,
                base_sha=None,
                upstream_request_id="request-1",
            )
        )
        self.store.open_circuit("shared-credential", "core", now + 90, now=now)
        self.assertTrue(
            self.store.acquire_lease("active-fp", "owner-one", now, now + 10)
        )

        reopened = SQLiteStore(self.database)
        self.assertEqual(reopened.get_cache("cache-fp")["body"], {"number": 781})
        self.assertEqual(
            reopened.get_circuit_retry_at("shared-credential", "core", now + 1),
            now + 90,
        )
        self.assertFalse(
            reopened.acquire_lease("active-fp", "owner-two", now + 1, now + 20)
        )
        self.assertTrue(
            reopened.acquire_lease("active-fp", "owner-two", now + 11, now + 30)
        )

    def test_rate_limit_circuits_are_resource_scoped_with_global_secondary_scope(self):
        now = 2000.0
        self.store.open_circuit("credential", "search", now + 60, now=now)
        self.assertEqual(
            self.store.get_circuit_retry_at("credential", "search", now + 1),
            now + 60,
        )
        self.assertIsNone(
            self.store.get_circuit_retry_at("credential", "core", now + 1)
        )

        self.store.open_circuit("credential", "*", now + 90, now=now)
        self.assertEqual(
            self.store.get_circuit_retry_at("credential", "core", now + 1),
            now + 90,
        )
        self.assertEqual(
            self.store.get_circuit_retry_at("credential", "search", now + 1),
            now + 90,
        )
        self.assertEqual(
            self.store.get_circuit_failure_count("credential", "search"),
            1,
        )
        self.assertEqual(
            self.store.get_circuit_failure_count("credential", "*"),
            1,
        )

    def test_bounded_cleanup_removes_only_expired_rows_and_preserves_circuits(self):
        now = 5000.0
        # Expired cache entry, published while its owner lease is still live.
        self.assertTrue(
            self.store.acquire_lease("expired-cache", "expired-owner", now - 10, now + 10)
        )
        self.assertTrue(
            self.store.publish_cache(
                fingerprint="expired-cache",
                owner_token="expired-owner",
                now=now,
                body={"stale": True},
                status_code=200,
                etag=None,
                last_modified=None,
                fetched_at=now - 100,
                expires_at=now - 1,
                resource_type="pull_request",
                resource_id="repo#1",
                head_sha=None,
                base_sha=None,
                upstream_request_id=None,
            )
        )
        # A fresh cache entry and active lease must remain untouched.
        self.assertTrue(
            self.store.acquire_lease("fresh-cache", "fresh-owner", now - 1, now + 100)
        )
        self.assertTrue(
            self.store.publish_cache(
                fingerprint="fresh-cache",
                owner_token="fresh-owner",
                now=now,
                body={"fresh": True},
                status_code=200,
                etag=None,
                last_modified=None,
                fetched_at=now,
                expires_at=now + 100,
                resource_type="pull_request",
                resource_id="repo#2",
                head_sha=None,
                base_sha=None,
                upstream_request_id=None,
            )
        )
        self.assertTrue(
            self.store.acquire_lease("expired-lease", "old-owner", now - 20, now - 10)
        )
        self.assertTrue(
            self.store.acquire_lease("active-lease", "live-owner", now - 1, now + 100)
        )
        self.store.record_event("event-old", "old", None, None, None, now - 100)
        self.store.record_event("event-new", "new", None, None, None, now - 1)
        self.store.open_circuit("credential", "core", now + 600, now=now)

        deleted = self.store.cleanup_expired(
            now=now,
            events_before=now - 50,
            cache_limit=1,
            lease_limit=1,
            event_limit=1,
        )

        self.assertEqual(deleted, {
            "cache_entries": 1,
            "request_leases": 1,
            "request_events": 1,
        })
        self.assertIsNone(self.store.get_cache("expired-cache"))
        self.assertEqual(self.store.get_cache("fresh-cache")["body"], {"fresh": True})
        self.assertTrue(
            self.store.acquire_lease("active-lease", "other-owner", now + 1, now + 50)
            is False
        )
        self.assertTrue(
            self.store.acquire_lease("expired-lease", "new-owner", now + 1, now + 50)
        )
        self.assertEqual(
            self.store.get_circuit_retry_at("credential", "core", now + 1),
            now + 600,
        )

    def test_in_memory_database_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "persistent database path"):
            SQLiteStore(":memory:")

    def test_unsupported_older_schema_is_rejected_without_implicit_migration(self):
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TABLE schema_meta")
            connection.execute("CREATE TABLE schema_meta (version INTEGER NOT NULL)")
            connection.execute("INSERT INTO schema_meta(version) VALUES (1)")
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(RuntimeError, "schema version is unsupported"):
            SQLiteStore(self.database)

    def test_unversioned_database_with_legacy_tables_is_rejected_without_adoption(self):
        legacy_database = Path(self.temp.name) / "legacy-unversioned.sqlite3"
        connection = sqlite3.connect(legacy_database)
        try:
            connection.execute(
                "CREATE TABLE cache_entries (fingerprint TEXT PRIMARY KEY)"
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(RuntimeError, "no schema marker"):
            SQLiteStore(legacy_database)

        connection = sqlite3.connect(legacy_database)
        try:
            names = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            connection.close()
        self.assertIn("cache_entries", names)
        self.assertNotIn("schema_meta", names)

    def test_schema_marker_must_contain_exactly_one_version_row(self):
        connection = sqlite3.connect(self.database)
        try:
            connection.execute(
                "INSERT INTO schema_meta(version) VALUES (?)",
                (SQLiteStore.SCHEMA_VERSION,),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(RuntimeError, "schema version is unsupported"):
            SQLiteStore(self.database)

    def test_schema_version_requires_consecutive_failures_column(self):
        database = Path(self.temp.name) / "missing-rate-limit-column.sqlite3"
        connection = sqlite3.connect(database)
        try:
            connection.execute("CREATE TABLE schema_meta (version INTEGER NOT NULL)")
            connection.execute(
                "INSERT INTO schema_meta(version) VALUES (?)",
                (SQLiteStore.SCHEMA_VERSION,),
            )
            connection.execute(
                """
                CREATE TABLE cache_entries (
                    fingerprint TEXT PRIMARY KEY,
                    status_code INTEGER NOT NULL,
                    body_json TEXT NOT NULL,
                    etag TEXT,
                    last_modified TEXT,
                    fetched_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    resource_type TEXT NOT NULL,
                    resource_id TEXT NOT NULL,
                    head_sha TEXT,
                    base_sha TEXT,
                    upstream_request_id TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE rate_limit_state (
                    credential_scope TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    remaining INTEGER,
                    retry_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (credential_scope, resource)
                )
                """
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(RuntimeError, "rate-limit table"):
            SQLiteStore(database)

    def test_schema_version_requires_expiry_and_owner_lease_columns(self):
        database = Path(self.temp.name) / "missing-lease-columns.sqlite3"
        source = sqlite3.connect(self.database)
        target = sqlite3.connect(database)
        try:
            source.backup(target)
            target.execute("DROP TABLE request_leases")
            target.execute(
                """
                CREATE TABLE request_leases (
                    fingerprint TEXT PRIMARY KEY,
                    owner_token TEXT NOT NULL
                )
                """
            )
            target.commit()
        finally:
            source.close()
            target.close()

        with self.assertRaisesRegex(RuntimeError, "lease table"):
            SQLiteStore(database)

    def test_schema_version_requires_upstream_request_id_event_column(self):
        database = Path(self.temp.name) / "missing-event-column.sqlite3"
        connection = sqlite3.connect(database)
        try:
            connection.execute("CREATE TABLE schema_meta (version INTEGER NOT NULL)")
            connection.execute(
                "INSERT INTO schema_meta(version) VALUES (?)",
                (SQLiteStore.SCHEMA_VERSION,),
            )
            connection.execute(
                """
                CREATE TABLE cache_entries (
                    fingerprint TEXT PRIMARY KEY,
                    status_code INTEGER NOT NULL,
                    body_json TEXT NOT NULL,
                    etag TEXT,
                    last_modified TEXT,
                    fetched_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    resource_type TEXT NOT NULL,
                    resource_id TEXT NOT NULL,
                    head_sha TEXT,
                    base_sha TEXT,
                    upstream_request_id TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE rate_limit_state (
                    credential_scope TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    remaining INTEGER,
                    retry_at REAL NOT NULL,
                    consecutive_failures INTEGER NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (credential_scope, resource)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE request_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    upstream_status INTEGER,
                    latency_ms INTEGER,
                    safe_error_class TEXT,
                    observed_at REAL NOT NULL
                )
                """
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(RuntimeError, "request-event table"):
            SQLiteStore(database)



    @unittest.skipUnless(os.name == "posix", "POSIX filesystem permission contract")
    def test_database_and_parent_directory_are_owner_only(self):
        self.assertEqual(stat.S_IMODE(self.database.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.database.stat().st_mode), 0o600)

        # The directory protects WAL/SHM sidecars as well as the main database.
        keeper = self.store._connect()
        try:
            self.store.open_circuit("private-test", "core", time.time() + 60)
            self.assertEqual(stat.S_IMODE(self.database.parent.stat().st_mode), 0o700)
        finally:
            keeper.close()

    @unittest.skipUnless(os.name == "posix", "POSIX filesystem permission contract")
    def test_existing_permissive_database_is_tightened_before_open(self):
        database = Path(self.temp.name) / "permissive-existing.sqlite3"
        connection = sqlite3.connect(database)
        connection.close()
        database.chmod(0o644)

        SQLiteStore(database)

        self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o600)

    @unittest.skipUnless(os.name == "posix", "POSIX filesystem permission contract")
    def test_insecure_database_parent_is_rejected(self):
        parent = Path(self.temp.name) / "shared-directory"
        parent.mkdir(mode=0o700)
        parent.chmod(0o755)

        with self.assertRaisesRegex(ValueError, "parent directory.*mode 0700"):
            SQLiteStore(parent / "gateway.sqlite3")

    @unittest.skipUnless(os.name == "posix", "POSIX filesystem permission contract")
    def test_database_symlink_is_rejected_without_opening_target(self):
        target = Path(self.temp.name) / "target.sqlite3"
        sqlite3.connect(target).close()
        link = Path(self.temp.name) / "linked.sqlite3"
        link.symlink_to(target)
        original_size = target.stat().st_size

        with self.assertRaisesRegex(ValueError, "regular, non-symlink"):
            SQLiteStore(link)

        self.assertEqual(target.stat().st_size, original_size)

    @unittest.skipUnless(os.name == "posix", "POSIX filesystem permission contract")
    def test_database_hard_link_is_rejected(self):
        target = Path(self.temp.name) / "target-hardlink.sqlite3"
        sqlite3.connect(target).close()
        linked = Path(self.temp.name) / "linked-hardlink.sqlite3"
        os.link(target, linked)

        with self.assertRaisesRegex(ValueError, "single-link"):
            SQLiteStore(linked)


if __name__ == "__main__":
    unittest.main()
