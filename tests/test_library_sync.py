import hashlib
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from research_app import library_changes as changes, library_sync as sync, storage


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], encoding="utf-8", stderr=subprocess.PIPE).strip()


def publish_now(store, method, *args):
    """Test driver simulates the independent Actions publisher."""
    try:
        return getattr(store, method)(*args)
    except sync.PublicationPending:
        return sync.promote(store, store.incoming())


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
        (self.checkout / "README.md").write_text("Application code\n", encoding="utf-8")
        git(self.checkout, "add", "README.md")
        git(self.checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "-m", "Initialize")
        git(self.checkout, "push", "origin", "HEAD:main")
        self.store = sync.GitLibrary(self.checkout)
        self.assets = self.root / "live"
        self.db = storage.open_library(self.assets / "research.db")
        self.addCleanup(self.db.close)

    def source(self, name, raw):
        path = "sources/" + name
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        with storage.transaction(self.db):
            storage.add_source(self.db, name, digest, path, {})
            storage.put_atom(self.db, digest, {"source_id": name, "claim_id": name, "summary": raw.decode()})

    def test_lfs_base_once_delta_only_and_cold_restore(self):
        publish_now(self.store, "initialize", self.db, self.assets)
        initial = git(self.remote, "rev-parse", "main")
        self.assertTrue(git(self.remote, "show", "main:data/base/research.db").startswith(sync.LFS_HEADER))
        self.assertEqual(git(self.remote, "show", "main:README.md"), "Application code")
        self.assertEqual(git(self.remote, "show", "main:data/.gitattributes"), sync.LFS_ATTRIBUTES.strip())
        self.source("one.txt", b"energy and trade")
        first = publish_now(self.store, "publish", self.db, self.assets)
        self.assertNotEqual(first, initial)
        self.assertEqual(set(git(self.remote, "diff", "--name-only", initial, first).splitlines()),
                         {"data/manifest.json", "data/changes/000000000001.jsonl"})
        self.assertNotIn("sources/", git(self.remote, "ls-tree", "-r", "--name-only", "main"))
        self.assertEqual(publish_now(self.store, "publish", self.db, self.assets), first)
        self.source("two.txt", b"artificial intelligence")
        second = publish_now(self.store, "publish", self.db, self.assets)
        self.assertEqual(set(git(self.remote, "diff", "--name-only", first, second).splitlines()),
                         {"data/manifest.json", "data/changes/000000000002.jsonl"})
        self.assertEqual(git(self.remote, "show", "main:data/base/research.db"),
                         git(self.remote, "show", initial + ":data/base/research.db"))
        cold = self.root / "cold-checkout"
        git(self.root, "clone", "--no-checkout", self.remote.as_uri(), str(cold))
        restored_path = sync.GitLibrary(cold).restore(self.root / "restored")
        restored = storage.open_library(restored_path)
        try:
            self.assertEqual(storage.current_atoms(restored), storage.current_atoms(self.db))
            self.assertEqual(changes.head(restored), changes.head(self.db))
        finally:
            restored.close()
        self.assertFalse((restored_path.parent / "sources").exists())
        with self.assertRaises(FileExistsError):
            self.store.restore(restored_path.parent)

    def test_web_capture_metadata_requires_no_raw_object(self):
        publish_now(self.store, "initialize", self.db, self.assets)
        base = git(self.remote, "rev-parse", "main")
        raw_hash = "sha256:" + hashlib.sha256(b"<article>Original HTML</article>").hexdigest()
        snap_hash = "sha256:" + hashlib.sha256(b"normalized web snapshot").hexdigest()
        with storage.transaction(self.db):
            storage.add_source(self.db, "page", snap_hash, "sources/page.web.json",
                               {"acceptance": {"capture": {"raw_hash": raw_hash}}})
        head = publish_now(self.store, "publish", self.db, self.assets)
        self.assertEqual(set(git(self.remote, "diff", "--name-only", base, head).splitlines()),
                         {"data/manifest.json", "data/changes/000000000001.jsonl"})
        restored = self.store.restore(self.root / "restored")
        self.assertFalse((restored.parent / "sources").exists())
        self.assertFalse((restored.parent / "artifacts").exists())

    def test_project_artifacts_are_content_addressed_and_restore(self):
        from research_app import library_artifacts
        publish_now(self.store, "initialize", self.db, self.assets)
        folder = self.assets/"projects"/"P"
        result = folder/"output"/"R"/"result.md"
        result.parent.mkdir(parents=True)
        result.write_text("first result",encoding="utf-8")
        (result.parent/"duplicate.md").write_text("first result",encoding="utf-8")
        with storage.transaction(self.db):
            self.db.execute("INSERT INTO projects VALUES ('P','project','question')")
            library_artifacts.capture_run(self.db,self.assets,"P",folder,"R")
        first = publish_now(self.store, "publish", self.db, self.assets)
        paths = git(self.remote,"ls-tree","-r","--name-only","main").splitlines()
        objects = [p for p in paths if p.startswith("data/artifacts/")]
        self.assertEqual(len(objects),1)
        self.assertTrue(git(self.remote,"show","main:"+objects[0]).startswith(sync.LFS_HEADER))
        with storage.transaction(self.db):
            library_artifacts.capture_run(self.db,self.assets,"P",folder,"R")
        self.assertEqual(publish_now(self.store, "publish", self.db, self.assets),first)
        result.write_text("revised result",encoding="utf-8")
        with storage.transaction(self.db):
            library_artifacts.capture_run(self.db,self.assets,"P",folder,"R")
        second = publish_now(self.store, "publish", self.db, self.assets)
        diff = git(self.remote,"diff","--name-only",first,second).splitlines()
        self.assertEqual(len([p for p in diff if p.startswith("data/artifacts/")]),1)
        self.assertNotIn("data/base/research.db",diff)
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
        publish_now(self.store, "initialize", self.db, self.assets)
        initial = git(self.remote, "rev-parse", "main")
        self.source("one.txt", b"first")
        original = self.store._git
        def failed(root, *args, **kwargs):
            if args[0] == "push":
                raise sync.SyncError("simulated push failure")
            return original(root, *args, **kwargs)
        with patch.object(self.store, "_git", side_effect=failed):
            with self.assertRaises(sync.SyncError):
                publish_now(self.store, "publish", self.db, self.assets)
        self.assertEqual(git(self.remote, "rev-parse", "main"), initial)
        first = publish_now(self.store, "publish", self.db, self.assets)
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
        publish_now(self.store, "initialize", self.db, self.assets)
        initial = git(self.remote, "rev-parse", "main")
        with storage.transaction(self.db):
            self.db.execute("INSERT INTO projects VALUES ('P','project','question')")
            self.db.execute("INSERT INTO project_files VALUES ('P','output/R/result.md',?)",
                            ("sha256:" + hashlib.sha256(b"missing result").hexdigest(),))
        with self.assertRaises(sync.SyncError):
            publish_now(self.store, "publish", self.db, self.assets)
        self.assertEqual(git(self.remote, "rev-parse", "main"), initial)

    def test_legacy_manifest_rejected(self):
        manifest = {"schema": 1, "base_hash": "a"*64, "base_seq": 0,
                    "base_head": changes.GENESIS, "seq": 0, "head": changes.GENESIS}
        with self.assertRaisesRegex(sync.SyncError, "invalid data manifest"):
            sync.validate_manifest(manifest)

    def test_actions_promotes_only_verified_candidates_and_cleans_ref(self):
        client = sync.GitLibrary(self.checkout)
        initial = git(self.remote, "rev-parse", "main")
        with self.assertRaises(sync.PublicationPending):
            client.initialize(self.db, self.assets)
        pending = client.incoming()
        self.assertEqual(git(self.remote, "rev-parse", "main"), initial)
        with self.assertRaises(sync.PublicationPending):
            client.initialize(self.db, self.assets)
        self.assertEqual(client.incoming(), pending)
        self.assertEqual(sync.promote(client, pending), pending)
        self.assertIsNone(client.incoming())
        self.assertEqual(sync.promote(client, pending), pending)
        self.source("new.txt", b"Energy growth")
        with self.assertRaises(sync.PublicationPending):
            client.publish(self.db, self.assets)
        second = client.incoming()
        self.assertEqual(git(self.remote, "rev-parse", "main"), pending)
        sync.promote(client, second)
        self.assertEqual(git(self.remote, "rev-parse", "main"), second)
        self.assertIsNone(client.incoming())
        self.assertEqual(client.publish(self.db, self.assets), second)
        self.assertEqual(set(git(self.remote, "diff", "--name-only", pending, second).splitlines()),
                         {"data/manifest.json", "data/changes/000000000001.jsonl"})
        restored = client.restore(self.root / "actions-restored")
        with closing(storage.open_library(restored)) as db:
            self.assertEqual(storage.current_atoms(db), storage.current_atoms(self.db))
            self.assertEqual(changes.head(db), changes.head(self.db))
        with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed database"):
            db.execute("SELECT 1")

    def test_actions_rejects_candidate_with_unrelated_file(self):
        publish_now(self.store, "initialize", self.db, self.assets)
        initial = git(self.remote, "rev-parse", "main")
        client = sync.GitLibrary(self.checkout)
        self.source("new.txt", b"Energy growth")
        with self.assertRaises(sync.PublicationPending):
            client.publish(self.db, self.assets)
        pending = client.incoming()
        with client._tree(sync.INCOMING) as (root, _):
            (root / "unexpected.txt").write_text("not a data transaction", encoding="utf-8")
            git(root, "add", "unexpected.txt")
            git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "Unexpected")
            git(root, "push", "origin", "HEAD:" + sync.INCOMING)
        with self.assertRaises(sync.SyncError):
            sync.promote(client, pending)
        with self.assertRaisesRegex(sync.SyncError, "unauthorized path"):
            sync.promote(client, client.incoming())
        self.assertEqual(git(self.remote, "rev-parse", "main"), initial)

    def test_actions_rejects_unreferenced_lfs_object(self):
        publish_now(self.store, "initialize", self.db, self.assets)
        initial = git(self.remote, "rev-parse", "main")
        client = sync.GitLibrary(self.checkout)
        self.source("new.txt", b"Energy growth")
        with self.assertRaises(sync.PublicationPending):
            client.publish(self.db, self.assets)
        with client._tree(sync.INCOMING) as (root, _):
            raw = b"unreferenced material"
            relative = "data/artifacts/" + hashlib.sha256(raw).hexdigest()
            (root / "data/artifacts").mkdir(exist_ok=True)
            (root / relative).write_bytes(raw)
            git(root, "add", relative)
            git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "Unreferenced")
            git(root, "push", "origin", "HEAD:" + sync.INCOMING)
        with self.assertRaisesRegex(sync.SyncError, "unreferenced artifact"):
            sync.promote(client, client.incoming())
        self.assertEqual(git(self.remote, "rev-parse", "main"), initial)

    def test_fixed_public_repository_verification(self):
        import io
        url = "https://github.com/" + sync.REPOSITORY + ".git"
        client = sync.github_library(self.checkout, sync.REPOSITORY, "fixture-token")
        with patch.object(sync, "urlopen", return_value=io.StringIO('{"private": false, "full_name": "BichengNiu/research_v1.0"}')):
            client.remote_check(url, url)
        with self.assertRaises(sync.SyncError):
            client.remote_check(url, "https://github.com/example/other.git")
        with self.assertRaises(ValueError):
            sync.github_library(self.checkout, "example/other", "fixture-token")
        with self.assertRaises(ValueError):
            sync.github_library(self.checkout, sync.REPOSITORY, "")

    def test_git_failure_diagnostics_never_expose_stderr(self):
        for operation, stderr, expected in (
                ("push", "403 secret-token", "授权失败"),
                ("lfs install", "missing secret-token", "Git LFS"),
                ("fetch", "could not resolve secret-token", "网络连接失败"),
                ("worktree", "secret-token", "操作失败")):
            with self.subTest(operation=operation):
                with patch.object(sync.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 1, "", stderr)):
                    with self.assertRaisesRegex(sync.SyncError, expected) as caught:
                        args = operation.split()
                        self.store._git(self.checkout, *args)
                    self.assertNotIn("secret-token", str(caught.exception))

    def test_github_api_authentication_failure_has_safe_status(self):
        from urllib.error import HTTPError
        url = "https://github.com/" + sync.REPOSITORY + ".git"
        client = sync.github_library(self.checkout, sync.REPOSITORY, "fixture-token")
        with patch.object(sync, "urlopen", side_effect=HTTPError(url, 401, "secret-token", {}, None)):
            with self.assertRaisesRegex(sync.SyncError, "GitHub API 401") as caught:
                client.remote_check(url, url)
            self.assertNotIn("secret-token", str(caught.exception))

    def test_github_credential_helper_is_scoped_and_does_not_persist(self):
        client = sync.github_library(self.checkout, sync.REPOSITORY, "fixture-token")
        config = self.checkout / ".git" / "config"
        before = config.read_bytes()
        for host, allowed in (("github.com", True), ("example.invalid", False)):
            result = subprocess.run(
                ["git", "-C", str(self.checkout), "credential", "fill"],
                input=f"protocol=https\nhost={host}\n\n", text=True,
                capture_output=True, env=client.env)
            if allowed:
                self.assertEqual(result.returncode, 0)
                self.assertIn("username=x-access-token", result.stdout)
                self.assertIn("password=fixture-token", result.stdout)
            else:
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("fixture-token", result.stdout + result.stderr)
        self.assertEqual(config.read_bytes(), before)

    def test_git_push_failure_from_stdout_is_classified(self):
        with patch.object(sync.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, "batch response: storage quota exceeded secret-token", "failed to push")):
            with self.assertRaisesRegex(sync.SyncError, "额度受限") as caught:
                self.store._git(self.checkout, "push", "origin", "HEAD")
        self.assertNotIn("secret-token", str(caught.exception))

    def test_network_origin_without_verification_rejected(self):
        git(self.checkout, "remote", "set-url", "origin", "https://github.com/example/public.git")
        with self.assertRaises(sync.SyncError):
            publish_now(self.store, "publish", self.db, self.assets)


if __name__ == "__main__":
    unittest.main()
