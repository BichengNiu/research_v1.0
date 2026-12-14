"""Real Retrieve publication -> shared SQLite, with deterministic model fixtures."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import unittest

from filelock import Timeout

from research_app import library_changes, library_ingest, storage
from research_app import projects as projects_mod
from research_core import common
from research_app import host
from research_core import ingest
from test_synthesize import retrieval


class SharedIntake(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(host, "model", return_value={"fields": {}}))

    def initialize(self, uploads):
        return library_ingest.initialize_batch(self.root, uploads, provider="deepseek",
                    api_key="fixture-key", credential_secret="fixture-secret")

    @staticmethod
    def compare(prompt, payload):
        return {eid: {"relation": "pending", "related_ids": [],
                                   "increment": "", "reason": "模拟判断，待独立复核"}
                              for eid in payload["targets"]}

    def accepted(self, folder):
        # Existing deterministic annotations exercise the actual Retrieve plan/commit/finish.
        retrieval(folder, "fixture")
        state = projects_mod.read_project(folder)
        state.update(phase="evidence_review", catalog_run="fixture-catalog")
        projects_mod.save(folder / "state.json", state)

    def test_discard_only_deletes_the_target_batch(self):
        old, _ = self.initialize([("old.txt", "机构A预计2026年石油GDP增长6.5%。".encode())])
        self.accepted(old)
        library_ingest.publish_batch(self.root, old, self.compare)
        folder, _ = self.initialize([("new.txt", b"New report")])
        library_ingest.discard_batch(self.root, folder)
        self.assertFalse(folder.exists())
        self.assertTrue(old.exists())
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(len(storage.current_atoms(db)), 1)
        new, _ = self.initialize([("new.txt", b"New report")])
        self.assertTrue(new.exists())

    def test_discard_rejects_a_queued_or_write_locked_batch(self):
        folder, _ = self.initialize([("report.txt", b"Report")])
        state = projects_mod.read_project(folder)
        projects_mod.save(folder / "state.json", dict(state, phase="retrieve_queued"))
        with self.assertRaises(ValueError):
            library_ingest.discard_batch(self.root, folder)
        projects_mod.save(folder / "state.json", state)
        with projects_mod.project_lock(folder), ThreadPoolExecutor() as pool:
            with self.assertRaises(Timeout):
                pool.submit(library_ingest.discard_batch, self.root, folder).result()
        self.assertTrue(folder.exists())

    def test_discard_rejects_a_published_batch_even_with_stale_state(self):
        folder, _ = self.initialize([("first.txt", "机构A预计2026年石油GDP增长6.5%。".encode())])
        self.accepted(folder)
        accepted = projects_mod.read_project(folder)
        library_ingest.publish_batch(self.root, folder, self.compare)
        with self.assertRaises(ValueError):
            library_ingest.discard_batch(self.root, folder)
        projects_mod.save(folder / "state.json", accepted)
        with self.assertRaises(ValueError):
            library_ingest.discard_batch(self.root, folder)
        self.assertTrue(folder.exists())

    def test_discard_rejects_non_uuid_and_outside_paths(self):
        folder, _ = self.initialize([("report.txt", b"Report")])
        invalid = folder.parent / "not-a-uuid"
        invalid.mkdir()
        for target in (invalid, folder.parent, self.root / folder.name):
            with self.subTest(target=target), self.assertRaises(ValueError):
                library_ingest.discard_batch(self.root, target)
        self.assertTrue(invalid.exists())
        self.assertTrue(folder.exists())

    def test_two_independent_batches_and_pre_ai_dedup(self):
        first = "机构A预计2026年石油GDP增长6.5%。\n机构A认为石油增产是增长动力。\n".encode()
        second = "机构B认为生产配额放宽促进产出增长。\n".encode()
        folder, duplicates = self.initialize([("first.txt", first)])
        self.assertEqual(duplicates, [])
        self.assertEqual(folder.parent, self.root / ".intake")
        with self.assertRaises(ValueError):
            self.initialize([("second.txt", second)])
        self.accepted(folder)
        self.assertEqual(library_ingest.publish_batch(self.root, folder, self.compare), 1)
        self.assertEqual(library_ingest.publish_batch(self.root, folder, self.compare), 0)
        with patch.object(projects_mod, "initialize_workspace", side_effect=AssertionError("duplicate reached AI")):
            self.assertEqual(self.initialize([("renamed.txt", first)]), (None, ["renamed.txt"]))
        later, duplicates = self.initialize([("duplicate.txt", first), ("second.txt", second)])
        self.assertEqual(duplicates, ["duplicate.txt"])
        self.accepted(later)
        self.assertEqual(library_ingest.publish_batch(self.root, later, self.compare), 1)
        with closing(storage.open_library(self.root / "research.db")) as db:
            rows = storage.current_atoms(db)
            self.assertEqual(len(rows), 3)
            self.assertEqual(len({row["source_id"] for row in rows}), 2)
            self.assertEqual(library_changes.head(db)[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM increments").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT count(*) FROM projects").fetchone(), (0,))
            for row in rows:
                self.assertFalse((self.root / row["source"]).exists())
                self.assertTrue(row["quote"])
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='chunks'").fetchone())
            self.assertNotIn("chunks", {row["table"] for batch in library_changes.batches_after(db, 0)
                                       for row in batch["changes"]})

    def test_batch_id_and_source_paths_follow_uploaded_bytes(self):
        # Cassette replay needs identical evidence IDs across independent runs of the same uploads.
        uploads = [("a.txt", "机构A预计2026年石油GDP增长6.5%。\n".encode()), ("b.txt", "机构B认为产出增长。\n".encode())]
        first, _ = self.initialize(uploads)
        with TemporaryDirectory() as other:
            again, _ = library_ingest.initialize_batch(Path(other), uploads, provider="deepseek",
                        api_key="fixture-key", credential_secret="fixture-secret")
            self.assertEqual(again.name, first.name)
            self.assertEqual(projects_mod.read_project(again)["sources"], projects_mod.read_project(first)["sources"])
            changed, _ = library_ingest.initialize_batch(Path(other) / "changed", uploads[:1],
                        provider="deepseek", api_key="fixture-key", credential_secret="fixture-secret")
            self.assertNotEqual(changed.name, first.name)
        self.assertTrue(projects_mod.UUID.fullmatch(first.name))
        with self.assertRaisesRegex(ValueError, "入库批次已存在"):
            projects_mod.initialize_workspace(self.root / ".intake", "资料入库", uploads, provider="deepseek",
                api_key="fixture-key", credential_secret="fixture-secret", scoped_sources=True)

    def test_web_intake_scoped_capture_and_duplicate(self):
        url = "https://example.org/research"
        raw = b"<html><head><title>Energy study</title></head><body><article><p>Energy output expands as producers increase investment and improve the reliability of electricity supplies across the region.</p></article></body></html>"
        with patch.object(host, "public_html", return_value=(raw, url, {})):
            folder, duplicates = library_ingest.initialize_web_batch(self.root, url,
                provider="deepseek", api_key="fixture-key", credential_secret="fixture-secret")
        self.assertEqual(duplicates, [])
        state = projects_mod.read_project(folder)
        self.assertEqual(state["phase"], "bibliography_review")
        self.assertTrue(state["sources"][0]["source"].startswith("sources/" + folder.name + "/web/"))
        source = state["sources"][0]
        captures = ingest.capture_receipts(folder / "library/web",
            [{"source": source["source"], "source_hash": source["hash"]}])
        self.assertEqual(captures[0]["raw_hash"], common.digest(raw))
        self.assertFalse((self.root / "artifacts").exists())
        self.assertFalse((self.root / source["source"]).exists())

    def test_cleanup_preserves_only_accepted_shared_data(self):
        raw = "机构A认为石油增产是增长动力。".encode()
        folder, _ = self.initialize([("first.txt", raw)])
        with self.assertRaises(ValueError):
            library_ingest.finish_batch(self.root, folder)
        self.accepted(folder)
        library_ingest.publish_batch(self.root, folder, self.compare)
        source = projects_mod.read_project(folder)["sources"][0]["source"]
        self.assertFalse((self.root / source).exists())
        self.assertTrue((folder / source).exists())
        with closing(storage.open_library(self.root / "research.db")) as db:
            atom, = storage.current_atoms(db)
            version = storage.atom_version(atom["source_hash"], atom)
            with storage.transaction(db):
                db.execute("UPDATE atom_versions SET payload='{}' WHERE hash=?", (version,))
            with self.assertRaises(ValueError):
                library_ingest.finish_batch(self.root, folder)
            self.assertTrue(folder.exists())
            with storage.transaction(db):
                db.execute("UPDATE atom_versions SET payload=? WHERE hash=?", (storage.encode(atom), version))
        library_ingest.finish_batch(self.root, folder)
        self.assertFalse(folder.exists())
        self.assertFalse((self.root / source).exists())
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(storage.current_atoms(db), [atom])
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='chunks'").fetchone())

    def test_failed_batch_does_not_leave_new_source_files(self):
        folder, _ = self.initialize([
            ("first.txt", "机构A认为石油增产是增长动力。".encode()),
            ("second.txt", "机构B认为生产配额放宽促进产出增长。".encode()),
        ])
        self.accepted(folder)
        state = projects_mod.read_project(folder)
        second = state["sources"][1]["source"]
        (folder / second).write_text("tampered", encoding="utf8")
        with self.assertRaises(ValueError):
            library_ingest.publish_batch(self.root, folder, self.compare)
        self.assertFalse(any(p.is_file() for p in (self.root / "sources").rglob("*")))
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sources").fetchone(), (0,))
            self.assertEqual(library_changes.head(db)[0], 0)

    def test_assessment_failure_and_concurrent_write_do_not_publish(self):
        first, _ = self.initialize([("first.txt", "机构A预计2026年石油GDP增长6.5%。\n".encode())])
        self.accepted(first)
        self.assertEqual(library_ingest.publish_batch(self.root, first,
            lambda *_: self.fail("first document must not call comparison model")), 1)
        library_ingest.finish_batch(self.root, first)
        with closing(storage.open_library(self.root / "research.db")) as db:
            baseline = storage.current_atoms(db)
            baseline_count = db.execute("SELECT count(*) FROM increments").fetchone()
        folder, _ = self.initialize([("second.txt",
            "机构A认为石油增产是增长动力。\n".encode())])
        self.accepted(folder)
        with self.assertRaises(ValueError):
            library_ingest.publish_batch(self.root, folder, lambda *_: {"invalid": True})
        self.assertFalse(any(p.is_file() for p in (self.root / "sources").rglob("*")))
        def concurrent(prompt, payload):
            with closing(storage.open_library(self.root / "research.db")) as db:
                with storage.transaction(db):
                    db.execute("INSERT INTO projects VALUES ('concurrent','Project','Question')")
            return self.compare(prompt, payload)
        with self.assertRaisesRegex(ValueError, "library changed"):
            library_ingest.publish_batch(self.root, folder, concurrent)
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(storage.current_atoms(db), baseline)
            self.assertEqual(db.execute("SELECT count(*) FROM increments").fetchone(), baseline_count)
            self.assertEqual(db.execute("SELECT count(*) FROM projects").fetchone(), (1,))
        self.assertEqual(library_ingest.publish_batch(self.root, folder, self.compare), 1)

    def test_unaccepted_and_tampered_source_never_publishes(self):
        folder, _ = self.initialize([("first.txt", "机构A认为石油增产是增长动力。".encode())])
        with self.assertRaises(ValueError):
            library_ingest.publish_batch(self.root, folder, self.compare)
        self.accepted(folder)
        source = projects_mod.read_project(folder)["sources"][0]["source"]
        (folder / source).write_text("tampered", encoding="utf8")
        with self.assertRaises(ValueError):
            library_ingest.publish_batch(self.root, folder, self.compare)
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(storage.current_atoms(db), [])
            self.assertEqual(library_changes.head(db)[0], 0)


if __name__ == "__main__":
    unittest.main()
