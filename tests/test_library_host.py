"""Verify local persistence and temporary workspace isolation."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import weakref
import gc

from research_app import library_host, storage


class Deployment(unittest.TestCase):
    def test_local_starts_fresh_and_old_project_untouched(self):
        with TemporaryDirectory() as tmp:
            old = Path(tmp) / "old-project"
            old.mkdir()
            (old / "state.json").write_text("old", encoding="utf-8")
            root = library_host.open_library(tmp)
            self.assertEqual(root, old.parent / "unified")
            with closing(storage.open_library(root / "research.db")) as db, storage.transaction(db):
                db.execute("INSERT INTO projects VALUES ('P','project','question')")
            self.assertEqual(library_host.open_library(tmp), root)
            with closing(storage.open_library(root / "research.db")) as db:
                self.assertEqual(db.execute("SELECT id FROM projects").fetchall(), [("P",)])
            self.assertEqual((old / "state.json").read_text(encoding="utf-8"), "old")

    def test_temporary_workspaces_have_independent_data_and_keys(self):
        first, second = library_host.TemporaryWorkspace(), library_host.TemporaryWorkspace()
        try:
            self.assertNotEqual(first.root, second.root)
            self.assertNotEqual(first.secret, second.secret)
            with closing(storage.open_library(first.root / "research.db")) as db, storage.transaction(db):
                db.execute("INSERT INTO projects VALUES ('P','project','question')")
            with closing(storage.open_library(second.root / "research.db")) as db:
                self.assertEqual(db.execute("SELECT id FROM projects").fetchall(), [])
            first.close()
            self.assertFalse(first.root.exists())
            self.assertTrue(second.root.exists())
        finally:
            first.close()
            second.close()

    def test_job_retains_temporary_directory(self):
        workspace = library_host.TemporaryWorkspace()
        path = workspace.root
        reference = weakref.ref(workspace)
        work = workspace.retain(lambda *, progress: path.exists())
        del workspace
        gc.collect()
        self.assertIsNotNone(reference())
        self.assertTrue(work(progress=None))
        del work
        gc.collect()
        self.assertFalse(path.exists())

    def test_active_download_blocks_cleanup_and_closed_workspace_cannot_be_reopened(self):
        workspace = library_host.TemporaryWorkspace()
        try:
            with workspace.use() as root:
                self.assertTrue(root.is_dir())
                with self.assertRaisesRegex(ValueError, "下载任务"):
                    workspace.close()
                self.assertTrue((root / "research.db").is_file())
            workspace.close()
            self.assertFalse(root.exists())
            with self.assertRaisesRegex(ValueError, "已清理"):
                with workspace.use():
                    self.fail("closed workspace was reopened")
            self.assertFalse(root.exists())
        finally:
            workspace.close()
