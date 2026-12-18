"""Committed revisions and no-op protection."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from research_app import library_changes as changes, storage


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


if __name__ == "__main__":
    unittest.main()
