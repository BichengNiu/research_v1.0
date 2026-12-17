"""Deployment bootstrap and explicit recovery, using a real local Git/LFS remote."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app import library_host, library_sync, storage
from test_library_sync import git


class Deployment(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote = self.root/"remote.git"
        self.remote.mkdir()
        git(self.remote,"init","--bare","--initial-branch=main")
        checkout = self.root/"checkout"
        git(self.root,"clone",self.remote.as_uri(),str(checkout))
        git(checkout,"-c","user.name=Test","-c","user.email=test@example.invalid","commit","--allow-empty","-m","Initialize")
        git(checkout,"push","origin","HEAD:main")
        self.store = library_sync.GitLibrary(checkout)

    def test_local_starts_fresh_and_old_project_untouched(self):
        old = self.root/"local"/"old-project"
        old.mkdir(parents=True)
        (old/"state.json").write_text("old",encoding="utf-8")
        host = library_host.LibraryHost(old.parent)
        self.assertEqual(host.open(),old.parent/"unified")
        self.assertFalse(host.pending())
        self.assertEqual((old/"state.json").read_text(encoding="utf-8"),"old")

    def test_remote_bootstrap_increment_and_cold_recovery(self):
        host = library_host.LibraryHost(self.root/"first",self.store)
        with self.assertRaises(library_sync.PublicationPending):
            host.open()
        library_sync.promote(self.store, self.store.incoming())
        root = host.open()
        first = git(self.remote,"rev-parse","main")
        self.assertFalse(host.pending())
        self.assertFalse(host.has_local_changes())
        with patch.object(self.store,"_tree",side_effect=AssertionError("manifest must not create worktree")):
            self.assertIsNotNone(self.store.manifest())
        self.assertEqual(host.open(),root)
        self.assertEqual(git(self.remote,"rev-parse","main"),first)
        db = storage.open_library(root/"research.db")
        try:
            with storage.transaction(db):
                db.execute("INSERT INTO projects VALUES ('P','project','question')")
        finally:
            db.close()
        self.assertTrue(host.pending())
        self.assertTrue(host.has_local_changes())
        with self.assertRaises(library_sync.PublicationPending):
            host.sync()
        library_sync.promote(self.store, self.store.incoming())
        host.sync()
        self.assertFalse(host.pending())
        self.assertFalse(host.has_local_changes())
        restored = library_host.LibraryHost(self.root/"cold",self.store)
        target = restored.open()
        db = storage.open_library(target/"research.db")
        try:
            self.assertEqual(db.execute("SELECT id FROM projects").fetchall(),[("P",)])
        finally:
            db.close()
        db = storage.open_library(root/"research.db")
        try:
            with storage.transaction(db):
                db.execute("INSERT INTO projects VALUES ('Q','second','question')")
        finally:
            db.close()
        with self.assertRaises(library_sync.PublicationPending):
            host.sync()
        library_sync.promote(self.store, self.store.incoming())
        host.sync()
        with self.assertRaises(library_sync.SyncError):
            restored.open()
        self.assertTrue((target/"research.db").is_file())

    def test_remote_check_precedes_clone(self):
        remote = library_sync.github_library(self.root/"unused",library_sync.REPOSITORY,"fixture")
        with patch.object(remote,"remote_check",side_effect=library_sync.SyncError("wrong repository")), \
             patch.object(library_sync,"github_library",return_value=remote), \
             patch.object(library_host.subprocess,"run") as call:
            with self.assertRaises(library_sync.SyncError):
                library_host.github_remote(self.root/"host",library_sync.REPOSITORY,"fixture")
            call.assert_not_called()


if __name__=="__main__":
    unittest.main()
