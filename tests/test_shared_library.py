import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path

from research_app import storage


class SharedLibrary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = storage.open_library(self.root / "research.db")
        self.addCleanup(self.db.close)

    def add(self, source="D1", digest="sha256:first"):
        return storage.add_source(self.db, source, digest, "sources/" + digest.split(":")[-1] + ".docx",
                                  {"title": "Example"})

    def atom(self, summary="Energy exports grew"):
        return {"source_id": "D1", "claim_id": "C1", "summary": summary,
                "subjects": ["energy", "trade"], "quote": "Energy and trade"}

    def test_duplicate_and_rollback(self):
        with storage.transaction(self.db):
            self.assertEqual(self.add(), ("D1", True))
            self.assertEqual(self.add("D2"), ("D1", False))
        with self.assertRaises(sqlite3.IntegrityError):
            with storage.transaction(self.db):
                self.add("D2", "sha256:second")
                self.db.execute("INSERT INTO sources(id) VALUES ('D2')")
        self.assertEqual(self.db.execute("SELECT count(*) FROM sources").fetchone(), (1,))

    def test_old_schema_is_rejected_without_migration(self):
        for version in (1, 2, storage.library_changes.SCHEMA_VERSION + 1):
            with self.subTest(version=version):
                old = self.root / f"unsupported-{version}.db"
                with closing(sqlite3.connect(old)) as db, db:
                    db.execute("CREATE TABLE chunks(payload TEXT)")
                    db.execute("INSERT INTO chunks VALUES ('historical content')")
                    db.execute(f"PRAGMA user_version = {version}")
                before = old.read_bytes()
                with self.assertRaisesRegex(ValueError, "unsupported library schema"):
                    storage.open_library(old)
                self.assertEqual(old.read_bytes(), before)
        self.assertIsNone(self.db.execute("SELECT name FROM sqlite_master WHERE name='chunks'").fetchone())

    def test_projects_share_frozen_versions_and_delete_independently(self):
        with storage.transaction(self.db):
            self.add()
            old = storage.put_atom(self.db, "sha256:first", self.atom())
            for project in ("P1", "P2"):
                self.db.execute("INSERT INTO projects VALUES (?,?,?)",
                                (project, project, "research"))
                storage.freeze_selection(self.db, project, "R1", [old])
            revised = storage.put_atom(self.db, "sha256:first", self.atom("Revised summary"))
            self.assertNotEqual(old, revised)
            self.db.execute("DELETE FROM projects WHERE id='P1'")
        self.assertEqual(storage.current_atoms(self.db), [self.atom("Revised summary")])
        self.assertEqual(storage.selected_atoms(self.db, "P2", "R1"), [self.atom()])
        self.assertEqual(self.db.execute("SELECT count(*) FROM atom_versions").fetchone(), (2,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM sources").fetchone(), (1,))

    def test_new_source_version_preserves_frozen_evidence(self):
        with storage.transaction(self.db):
            self.add()
            old = storage.put_atom(self.db, "sha256:first", self.atom())
            self.db.execute("INSERT INTO projects VALUES ('P1','Project','Question')")
            storage.freeze_selection(self.db, "P1", "R1", [old])
            self.add("D1", "sha256:second")
        self.assertEqual(storage.current_atoms(self.db), [])
        self.assertEqual(storage.selected_atoms(self.db, "P1", "R1"), [self.atom()])

    def test_same_claim_in_new_source_version_has_distinct_version(self):
        with storage.transaction(self.db):
            self.add()
            old = storage.put_atom(self.db, "sha256:first", self.atom())
            self.add("D1", "sha256:second")
            new = storage.put_atom(self.db, "sha256:second", self.atom())
        self.assertNotEqual(old, new)
        self.assertEqual(storage.current_atoms(self.db), [self.atom()])

    def test_uncommitted_writes_and_backup_rejected(self):
        with self.assertRaises(ValueError):
            self.add()
        with storage.transaction(self.db):
            self.add()
            with self.assertRaises(ValueError):
                storage.backup_library(self.db, self.root / "pending.db")
        self.assertFalse((self.root / "pending.db").exists())

    def test_invalid_source_and_selection_rejected(self):
        with storage.transaction(self.db):
            self.add()
            self.db.execute("INSERT INTO projects VALUES ('P1','Project','Question')")
            with self.assertRaises(ValueError):
                storage.put_atom(self.db, "sha256:missing", self.atom())
            with self.assertRaises(ValueError):
                storage.freeze_selection(self.db, "P1", "R1", [])
        with self.assertRaises(sqlite3.IntegrityError):
            with storage.transaction(self.db):
                storage.freeze_selection(self.db, "P1", "R1", ["unknown"])

    def test_open_existing_library_does_not_take_writer_lock(self):
        with storage.transaction(self.db):
            self.add()
            reader = storage.open_library(self.root / "research.db")
            try:
                self.assertEqual(reader.execute("SELECT count(*) FROM sources").fetchone(), (0,))
            finally:
                reader.close()

    def test_snapshot_round_trip(self):
        with storage.transaction(self.db):
            self.add()
            storage.put_atom(self.db, "sha256:first", self.atom())
        snapshot = storage.backup_library(self.db, self.root / "backup.db")
        restored = storage.open_library(snapshot)
        try:
            self.assertEqual(storage.current_atoms(restored), [self.atom()])
        finally:
            restored.close()
        with self.assertRaises(FileExistsError):
            storage.backup_library(self.db, snapshot)


if __name__ == "__main__":
    unittest.main()
