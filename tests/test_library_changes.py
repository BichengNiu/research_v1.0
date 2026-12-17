"""Committed revisions, no-op protection and one-time journal migration."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing

from research_app import library_changes as changes, search, storage


class LibraryRevision(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = storage.open_library(self.root / "live.db")
        self.addCleanup(self.db.close)

    def populate(self):
        with storage.transaction(self.db):
            storage.add_source(self.db, "D1", "sha256:one", "sources/one.txt", {"title": "Energy"})
            version = storage.put_atom(self.db, "sha256:one",
                                       {"source_id": "D1", "claim_id": "C1", "summary": "Energy"})
            self.db.execute("INSERT INTO projects VALUES ('P1','Project','Research')")
            self.db.execute("INSERT INTO projects VALUES ('P2','Project 2','Research')")
            storage.freeze_selection(self.db, "P1", "R1", [version])
            storage.freeze_selection(self.db, "P2", "R1", [version])
        return version

    def business_rows(self, db):
        return {table: db.execute(f"SELECT * FROM {table} ORDER BY {','.join(keys)}").fetchall()
                for table, (keys, _) in changes.TABLES.items()}

    def test_changed_transaction_advances_once_and_preserves_frozen_evidence(self):
        self.populate()
        before = changes.head(self.db)
        with storage.transaction(self.db):
            self.db.execute("UPDATE projects SET objective='Revised' WHERE id='P2'")
            storage.put_atom(self.db, "sha256:one",
                             {"source_id": "D1", "claim_id": "C1", "summary": "Revised"})
            self.db.execute("DELETE FROM projects WHERE id='P1'")
            self.assertEqual(changes.head(self.db), before)
        after = changes.head(self.db)
        self.assertEqual(after[0], before[0] + 1)
        self.assertNotEqual(after[1], before[1])
        self.assertEqual(storage.selected_atoms(self.db, "P2", "R1")[0]["summary"], "Energy")
        self.assertEqual(self.db.execute("SELECT count(*) FROM library_revision").fetchone(), (1,))

    def test_rollback_duplicate_and_noop_do_not_advance_revision(self):
        self.populate()
        before = changes.head(self.db)
        with self.assertRaises(RuntimeError):
            with storage.transaction(self.db):
                self.db.execute("DELETE FROM projects")
                raise RuntimeError("interrupted")
        with storage.transaction(self.db):
            self.assertFalse(storage.add_source(self.db, "D2", "sha256:one", "sources/duplicate.txt", {})[1])
            self.db.execute("UPDATE projects SET name=name")
        self.assertEqual(changes.head(self.db), before)
        self.assertEqual(self.db.execute("SELECT count(*) FROM projects").fetchone(), (2,))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM projects")

    def legacy_fixture(self, *, pending=False):
        self.populate()
        before = changes.head(self.db)
        rows = self.business_rows(self.db)
        self.db.execute("BEGIN IMMEDIATE")
        for table in changes.TABLES:
            for event in changes.EVENTS:
                self.db.execute(f"DROP TRIGGER revision_{table}_{event.lower()}")
                self.db.execute(f"CREATE TRIGGER log_{table}_{event.lower()} AFTER {event} ON {table} BEGIN SELECT 1; END")
        self.db.execute("DROP TABLE library_revision")
        self.db.execute("CREATE TABLE sync_control (id INTEGER PRIMARY KEY, mode TEXT NOT NULL)")
        self.db.execute("INSERT INTO sync_control VALUES (1,'idle')")
        self.db.execute("CREATE TABLE sync_pending (seq INTEGER PRIMARY KEY, table_name TEXT NOT NULL, before_row TEXT, after_row TEXT)")
        self.db.execute("CREATE TABLE sync_batches (seq INTEGER PRIMARY KEY, hash TEXT NOT NULL UNIQUE, payload TEXT NOT NULL)")
        self.db.execute("INSERT INTO sync_batches VALUES (?,?,?)", (*before, '{"changes":[]}'))
        if pending:
            self.db.execute("INSERT INTO sync_pending VALUES (1,'projects',NULL,'{}')")
        self.db.execute("PRAGMA user_version=2")
        self.db.commit()
        self.db.close()
        return before, rows

    def test_migration_preserves_every_business_table_and_revision(self):
        before, rows = self.legacy_fixture()
        with closing(storage.open_library(self.root / "live.db")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (changes.SCHEMA_VERSION,))
            self.assertEqual(self.business_rows(db), rows)
            self.assertEqual(changes.head(db), before)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertTrue(search.query_library(db, query="Energy"))
            self.assertFalse(db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'sync_%' OR name LIKE 'log_%'").fetchall())
            with storage.transaction(db):
                db.execute("UPDATE projects SET name='Updated' WHERE id='P1'")
            self.assertEqual(changes.head(db)[0], before[0] + 1)
            self.assertEqual(storage.selected_atoms(db, "P2", "R1")[0]["summary"], "Energy")

    def test_failed_migration_preserves_old_database(self):
        _, rows = self.legacy_fixture(pending=True)
        with self.assertRaisesRegex(ValueError, "unfinished"):
            storage.open_library(self.root / "live.db")
        with closing(sqlite3.connect(self.root / "live.db")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (2,))
            self.assertEqual(self.business_rows(db), rows)
            self.assertEqual(db.execute("SELECT count(*) FROM sync_pending").fetchone(), (1,))


if __name__ == "__main__":
    unittest.main()
