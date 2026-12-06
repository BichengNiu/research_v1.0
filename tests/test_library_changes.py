import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path

from research_app import library_changes as changes, storage


class IncrementalLibrary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = storage.open_library(self.root / "live.db")
        self.restored = storage.open_library(self.root / "restored.db")
        self.addCleanup(self.db.close)
        self.addCleanup(self.restored.close)

    def populate(self):
        with storage.transaction(self.db):
            storage.add_source(self.db, "D1", "sha256:one", "sources/one.txt",
                               {"title": "Energy"})
            version = storage.put_atom(self.db, "sha256:one",
                                       {"source_id": "D1", "claim_id": "C1", "summary": "Energy"})
            self.db.execute("INSERT INTO projects VALUES ('P1','Project','Research')")
            self.db.execute("INSERT INTO projects VALUES ('P2','Project 2','Research')")
            storage.freeze_selection(self.db, "P1", "R1", [version])
            storage.freeze_selection(self.db, "P2", "R1", [version])
        return version

    def batches(self):
        return list(changes.batches_after(self.db, 0))

    def assert_same(self):
        for table, (keys, _) in changes.TABLES.items():
            sql = f"SELECT * FROM {table} ORDER BY {','.join(keys)}"
            self.assertEqual(self.db.execute(sql).fetchall(), self.restored.execute(sql).fetchall())
        self.assertEqual(changes.head(self.db), changes.head(self.restored))

    def test_replay_insert_update_delete_and_frozen_selection(self):
        self.populate()
        with storage.transaction(self.db):
            self.db.execute("UPDATE projects SET objective='Revised' WHERE id='P2'")
            storage.put_atom(self.db, "sha256:one",
                             {"source_id": "D1", "claim_id": "C1", "summary": "Revised"})
            self.db.execute("DELETE FROM projects WHERE id='P1'")
        first, second = self.batches()
        self.assertTrue(changes.apply(self.restored, first))
        self.assertTrue(changes.apply(self.restored, second))
        self.assertFalse(changes.apply(self.restored, first))
        self.assertFalse(changes.apply(self.restored, second))
        self.assert_same()
        self.assertEqual(storage.selected_atoms(self.restored, "P2", "R1")[0]["summary"], "Energy")
        self.assertEqual(len(second["changes"]), 5)

    def test_rollback_duplicate_and_noop_generate_no_batch(self):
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

    def test_reject_legacy_transaction_even_with_valid_checksum(self):
        self.populate()
        batch = self.batches()[0]
        batch["schema"] = 1
        batch["hash"] = changes.digest({k: v for k, v in batch.items() if k != "hash"})
        with self.assertRaisesRegex(ValueError, "invalid batch version"):
            changes.apply(self.restored, batch)
        self.assertEqual(changes.head(self.restored), (0, changes.GENESIS))

    def test_reject_tampering_gaps_and_divergence(self):
        self.populate()
        with storage.transaction(self.db):
            self.db.execute("UPDATE projects SET name='Updated' WHERE id='P1'")
        first, second = self.batches()
        with self.assertRaises(ValueError):
            changes.apply(self.restored, second)
        corrupt = copy.deepcopy(first)
        corrupt["changes"][0]["after"]["id"] = "tampered"
        with self.assertRaises(ValueError):
            changes.apply(self.restored, corrupt)
        self.assertEqual(changes.head(self.restored), (0, changes.GENESIS))
        changes.apply(self.restored, first)
        with storage.transaction(self.restored):
            self.restored.execute("UPDATE projects SET name='Different' WHERE id='P1'")
        with self.assertRaises(ValueError):
            changes.apply(self.restored, second)

    def test_failed_replay_rolls_back_all_rows(self):
        self.populate()
        batch = copy.deepcopy(self.batches()[0])
        batch["changes"].append({"table": "projects", "before": {"id": "missing", "name": "x", "objective": "x"}, "after": None})
        batch["hash"] = changes.digest({k: v for k, v in batch.items() if k != "hash"})
        with self.assertRaises(ValueError):
            changes.apply(self.restored, batch)
        self.assertEqual(changes.head(self.restored), (0, changes.GENESIS))
        self.assertEqual(self.restored.execute("SELECT count(*) FROM sources").fetchone(), (0,))

    def test_snapshot_then_incremental_recovery(self):
        self.populate()
        self.restored.close()
        backup = storage.backup_library(self.db, self.root / "base.db")
        self.restored = storage.open_library(backup)
        self.addCleanup(self.restored.close)
        with storage.transaction(self.db):
            self.db.execute("UPDATE projects SET objective='New' WHERE id='P2'")
        pending = list(changes.batches_after(self.db, changes.head(self.restored)[0]))
        self.assertEqual(len(pending), 1)
        self.assertTrue(changes.apply(self.restored, pending[0]))
        self.assert_same()


if __name__ == "__main__":
    unittest.main()
