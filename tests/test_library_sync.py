import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from research_app import library_changes as changes, library_sync as sync, storage


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True, stderr=subprocess.PIPE).strip()


class GitLfsLibrary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.remote = self.root / "remote.git"
        self.remote.mkdir()
        git(self.remote, "init", "--bare", "--initial-branch=main")
        self.checkout = self.root / "checkout"
        git(self.root, "clone", self.remote.as_uri(), str(self.checkout))
        git(self.checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-m", "Initialize")
        git(self.checkout, "push", "origin", "HEAD:main")
        self.store = sync.GitLibrary(self.checkout)
        self.assets = self.root / "live"
        self.db = storage.open_library(self.assets / "research.db")
        self.addCleanup(self.db.close)

    def source(self, name, raw):
        path = "sources/" + name
        original = self.assets / path
        original.parent.mkdir(exist_ok=True)
        original.write_bytes(raw)
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        with storage.transaction(self.db):
            storage.add_source(self.db, name, digest, path, {}, [{"chunk_id": "B1", "text": raw.decode()}])
            storage.put_atom(self.db, digest, {"source_id": name, "claim_id": name, "summary": raw.decode()})

    def test_lfs_base_once_delta_only_and_cold_restore(self):
        self.store.initialize(self.db, self.assets)
        initial = git(self.remote, "rev-parse", "main")
        self.assertTrue(git(self.remote, "show", "main:base/research.db").startswith(sync.LFS_HEADER))
        self.source("one.txt", b"energy and trade")
        first = self.store.publish(self.db, self.assets)
        self.assertNotEqual(first, initial)
        self.assertEqual(set(git(self.remote, "diff", "--name-only", initial, first).splitlines()),
                         {"manifest.json", "changes/000000000001.jsonl", "sources/one.txt"})
        self.assertTrue(git(self.remote, "show", "main:sources/one.txt").startswith(sync.LFS_HEADER))
        self.assertEqual(self.store.publish(self.db, self.assets), first)
        self.source("two.txt", b"artificial intelligence")
        second = self.store.publish(self.db, self.assets)
        self.assertEqual(set(git(self.remote, "diff", "--name-only", first, second).splitlines()),
                         {"manifest.json", "changes/000000000002.jsonl", "sources/two.txt"})
        self.assertEqual(git(self.remote, "show", "main:base/research.db"),
                         git(self.remote, "show", initial + ":base/research.db"))
        cold = self.root / "cold-checkout"
        git(self.root, "clone", "--no-checkout", self.remote.as_uri(), str(cold))
        restored_path = sync.GitLibrary(cold).restore(self.root / "restored")
        restored = storage.open_library(restored_path)
        try:
            self.assertEqual(storage.current_atoms(restored), storage.current_atoms(self.db))
            self.assertEqual(changes.head(restored), changes.head(self.db))
        finally:
            restored.close()
        self.assertEqual((restored_path.parent / "sources/two.txt").read_bytes(), b"artificial intelligence")
        with self.assertRaises(FileExistsError):
            self.store.restore(restored_path.parent)

    def test_web_raw_capture_is_an_incremental_lfs_asset(self):
        self.store.initialize(self.db, self.assets)
        base = git(self.remote, "rev-parse", "main")
        raw = b"<article>Original HTML</article>"
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        path = "artifacts/" + digest[7:]
        (self.assets / "artifacts").mkdir()
        (self.assets / path).write_bytes(raw)
        snapshot = b"normalized web snapshot"
        snap_hash = "sha256:" + hashlib.sha256(snapshot).hexdigest()
        (self.assets / "sources").mkdir()
        (self.assets / "sources/page.web.json").write_bytes(snapshot)
        with storage.transaction(self.db):
            storage.add_source(self.db, "page", snap_hash, "sources/page.web.json",
                               {"acceptance": {"capture": {"raw_hash": digest}}}, [])
        head = self.store.publish(self.db, self.assets)
        self.assertIn(path, git(self.remote, "diff", "--name-only", base, head).splitlines())
        self.assertEqual(git(self.remote, "show", "main:" + sync.BASE),
                         git(self.remote, "show", base + ":" + sync.BASE))
        restored = self.store.restore(self.root / "restored")
        self.assertEqual((restored.parent / path).read_bytes(), raw)

    def test_project_artifacts_are_content_addressed_and_restore(self):
        from research_app import library_artifacts
        self.store.initialize(self.db,self.assets)
        folder = self.assets/"projects"/"P"
        result = folder/"output"/"R"/"result.md"
        result.parent.mkdir(parents=True)
        result.write_text("first result",encoding="utf-8")
        (result.parent/"duplicate.md").write_text("first result",encoding="utf-8")
        with storage.transaction(self.db):
            self.db.execute("INSERT INTO projects VALUES ('P','project','question')")
            library_artifacts.capture_run(self.db,self.assets,"P",folder,"R")
        first = self.store.publish(self.db,self.assets)
        paths = git(self.remote,"ls-tree","-r","--name-only","main").splitlines()
        objects = [p for p in paths if p.startswith("artifacts/")]
        self.assertEqual(len(objects),1)
        self.assertTrue(git(self.remote,"show","main:"+objects[0]).startswith(sync.LFS_HEADER))
        with storage.transaction(self.db):
            library_artifacts.capture_run(self.db,self.assets,"P",folder,"R")
        self.assertEqual(self.store.publish(self.db,self.assets),first)
        result.write_text("revised result",encoding="utf-8")
        with storage.transaction(self.db):
            library_artifacts.capture_run(self.db,self.assets,"P",folder,"R")
        second = self.store.publish(self.db,self.assets)
        diff = git(self.remote,"diff","--name-only",first,second).splitlines()
        self.assertEqual(len([p for p in diff if p.startswith("artifacts/")]),1)
        self.assertNotIn("base/research.db",diff)
        restored_path = self.store.restore(self.root/"restored")
        restored = storage.open_library(restored_path)
        try:
            target = restored_path.parent/"projects"/"P"
            library_artifacts.materialize(restored,restored_path.parent,"P",target)
            self.assertEqual((target/"output"/"R"/"result.md").read_text(encoding="utf-8"),"revised result")
            self.assertEqual((target/"output"/"R"/"duplicate.md").read_text(encoding="utf-8"),"first result")
        finally:
            restored.close()

    def test_push_failure_retry_and_divergent_writer(self):
        self.store.initialize(self.db, self.assets)
        initial = git(self.remote, "rev-parse", "main")
        self.source("one.txt", b"first")
        original = self.store._git
        def failed(root, *args, **kwargs):
            if args[0] == "push":
                raise sync.SyncError("simulated push failure")
            return original(root, *args, **kwargs)
        with patch.object(self.store, "_git", side_effect=failed):
            with self.assertRaises(sync.SyncError):
                self.store.publish(self.db, self.assets)
        self.assertEqual(git(self.remote, "rev-parse", "main"), initial)
        first = self.store.publish(self.db, self.assets)
        other = storage.open_library(self.root / "other.db")
        try:
            with storage.transaction(other):
                other.execute("INSERT INTO projects VALUES ('P1','Divergent','Question')")
            with self.assertRaises(sync.SyncError):
                self.store.publish(other, self.assets)
        finally:
            other.close()
        self.assertEqual(git(self.remote, "rev-parse", "main"), first)

    def test_invalid_asset_never_publishes(self):
        self.store.initialize(self.db, self.assets)
        initial = git(self.remote, "rev-parse", "main")
        self.source("one.txt", b"first")
        (self.assets / "sources/one.txt").write_bytes(b"corrupted")
        with self.assertRaises(sync.SyncError):
            self.store.publish(self.db, self.assets)
        self.assertEqual(git(self.remote, "rev-parse", "main"), initial)

    def test_network_origin_without_verification_rejected(self):
        git(self.checkout, "remote", "set-url", "origin", "https://github.com/example/public.git")
        with self.assertRaises(sync.SyncError):
            self.store.publish(self.db, self.assets)


if __name__ == "__main__":
    unittest.main()
