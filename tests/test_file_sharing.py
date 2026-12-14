"""Atomic writes, reads and project publication survive transient Windows sharing denials."""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from research_app import library_ingest
from research_app import host
from research_app import projects as projects_mod

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "research-retrieve" / "scripts"))
import common

REAL_REPLACE = os.replace
REAL_READ_BYTES = Path.read_bytes
REAL_RENAME = Path.rename
REAL_CLEANUP = tempfile.TemporaryDirectory.cleanup
REAL_SAVE = projects_mod.save
WEB_URL = "https://example.org/research"
WEB_HTML = (b"<html><head><title>Energy study</title></head><body><article><p>Energy output expands as producers "
            b"increase investment and improve the reliability of electricity supplies across the region.</p>"
            b"</article></body></html>")


def denied(times, real):
    calls = []

    def operation(*args):
        calls.append(args)
        if len(calls) <= times:
            raise PermissionError(13, "Access is denied")
        return real(*args)
    return operation, calls


class SharingRetry(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.json"
        projects_mod.save(self.state, {"n": 0})

    def leftovers(self):
        return sorted(p.name for p in self.state.parent.iterdir() if p != self.state)

    def test_replace_retries_transient_denial_on_windows(self):
        replace, calls = denied(3, REAL_REPLACE)
        with patch.object(common, "WINDOWS", True), patch.object(common.os, "replace", replace):
            projects_mod.save(self.state, {"n": 1})
        self.assertEqual(len(calls), 4)
        self.assertEqual(projects_mod.read(self.state), {"n": 1})
        self.assertEqual(self.leftovers(), [])

    def test_replace_denial_past_deadline_raises_and_keeps_old_state(self):
        replace, calls = denied(10**6, REAL_REPLACE)
        with patch.object(common, "WINDOWS", True), patch.object(common, "SHARING_RETRY_SECONDS", 0.05), \
                patch.object(common.os, "replace", replace):
            started = time.monotonic()
            with self.assertRaises(PermissionError):
                projects_mod.save(self.state, {"n": 1})
        self.assertLess(time.monotonic() - started, 1)
        self.assertGreater(len(calls), 1)
        self.assertEqual(projects_mod.read(self.state), {"n": 0})
        self.assertEqual(self.leftovers(), [])

    def test_non_windows_permission_error_is_not_retried(self):
        replace, calls = denied(1, REAL_REPLACE)
        with patch.object(common, "WINDOWS", False), patch.object(common.os, "replace", replace),                 self.assertRaises(PermissionError):
            projects_mod.save(self.state, {"n": 1})
        self.assertEqual(len(calls), 1)
        self.assertEqual(projects_mod.read(self.state), {"n": 0})

    def test_other_errors_are_not_retried(self):
        calls = []

        def replace(*args):
            calls.append(args)
            raise FileNotFoundError(2, "gone")
        with patch.object(common, "WINDOWS", True), patch.object(common.os, "replace", replace),                 self.assertRaises(FileNotFoundError):
            projects_mod.save(self.state, {"n": 1})
        self.assertEqual(len(calls), 1)

    def test_read_retries_transient_denial_on_windows(self):
        read_bytes, calls = denied(2, REAL_READ_BYTES)
        with patch.object(common, "WINDOWS", True), patch.object(Path, "read_bytes", read_bytes):
            self.assertEqual(projects_mod.read(self.state), {"n": 0})
        self.assertEqual(len(calls), 3)

    def test_read_denial_past_deadline_raises(self):
        read_bytes, _ = denied(10**6, REAL_READ_BYTES)
        with patch.object(common, "WINDOWS", True), patch.object(common, "SHARING_RETRY_SECONDS", 0.05), \
                patch.object(Path, "read_bytes", read_bytes), self.assertRaises(PermissionError):
            projects_mod.read(self.state)


@unittest.skipUnless(os.name == "nt", "real Windows sharing semantics")
class WindowsHandles(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.json"
        projects_mod.save(self.state, {"n": 0})

    def test_save_waits_for_open_reader_handle(self):
        opened = threading.Event()

        def hold():
            with open(self.state, "rb"):
                opened.set()
                time.sleep(0.3)
        reader = threading.Thread(target=hold)
        reader.start()
        try:
            opened.wait()
            projects_mod.save(self.state, {"n": 1})
        finally:
            reader.join()
        self.assertEqual(projects_mod.read(self.state), {"n": 1})

    def test_concurrent_saves_and_reads_never_fail(self):
        errors, counts = [], {"save": 0, "read": 0}
        stop = time.monotonic() + 2

        def run(kind, action):
            while time.monotonic() < stop:
                try:
                    action()
                    counts[kind] += 1
                except (OSError, ValueError) as error:
                    errors.append(repr(error))
        threads = [threading.Thread(target=run, args=("save", lambda i=i: projects_mod.save(
            self.state, {"n": i, "pad": "x" * 4000}))) for i in range(4)]
        threads += [threading.Thread(target=run, args=("read", lambda: projects_mod.read(self.state)))
                    for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors[:5], [])
        self.assertGreater(counts["save"], 0)
        self.assertGreater(counts["read"], 0)
        self.assertEqual(sorted(p.name for p in self.state.parent.iterdir()), ["state.json"])


class PublicationRetry(unittest.TestCase):
    """Project and intake folders are published by renaming a staged directory whose files may be held open."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(host, "model", return_value={"fields": {}}))
        self.enterContext(patch.object(host, "public_html", return_value=(WEB_HTML, WEB_URL, {})))

    def publish_project(self):
        return projects_mod.initialize_workspace(self.root / "owner", "project", [("a.txt", b"Energy report")],
                                             provider="deepseek", api_key="key", credential_secret="secret")

    def publish_web_batch(self):
        return library_ingest.initialize_web_batch(self.root, WEB_URL, provider="deepseek", api_key="key",
                                                   credential_secret="secret")[0]

    def staged_rename(self, times):
        calls = []

        def rename(path, target):
            if ".initializing-" in str(path):
                calls.append(target)
                if len(calls) <= times:
                    raise PermissionError(13, "Access is denied")
            return REAL_RENAME(path, target)
        return rename, calls

    @staticmethod
    def staged_cleanup(times):
        calls = []

        def cleanup(folder):
            if ".initializing-" in folder.name:
                calls.append(folder.name)
                if len(calls) <= times:
                    raise PermissionError(32, "The file is being used by another process")
            return REAL_CLEANUP(folder)
        return cleanup, calls

    def leftovers(self):
        return list(self.root.rglob(".initializing-*"))

    def test_publication_retries_transient_denial_on_windows(self):
        for publish in (self.publish_project, self.publish_web_batch):
            with self.subTest(publish=publish.__name__):
                rename, calls = self.staged_rename(2)
                with patch.object(common, "WINDOWS", True), patch.object(Path, "rename", rename):
                    folder = publish()
                self.assertEqual(len(calls), 3)
                self.assertEqual(projects_mod.read_project(folder)["phase"], "bibliography_review")
                self.assertEqual(self.leftovers(), [])

    def test_staging_cleanup_retries_transient_denial_after_publication(self):
        for publish in (self.publish_project, self.publish_web_batch):
            with self.subTest(publish=publish.__name__):
                cleanup, calls = self.staged_cleanup(2)
                with patch.object(common, "WINDOWS", True), patch.object(tempfile.TemporaryDirectory, "cleanup", cleanup):
                    folder = publish()
                self.assertEqual(len(calls), 3)
                self.assertEqual(projects_mod.read_project(folder)["phase"], "bibliography_review")
                self.assertEqual(self.leftovers(), [])

    def test_staging_cleanup_denial_past_deadline_raises(self):
        cleanup, calls = self.staged_cleanup(10**6)
        with patch.object(common, "WINDOWS", True), patch.object(common, "SHARING_RETRY_SECONDS", 0.05),                 patch.object(tempfile.TemporaryDirectory, "cleanup", cleanup), self.assertRaises(PermissionError):
            self.publish_project()
        self.assertGreater(len(calls), 1)

    def test_publication_denial_past_deadline_raises_without_partial_project(self):
        for publish, parent in ((self.publish_project, self.root / "owner"),
                                (self.publish_web_batch, self.root / ".intake")):
            with self.subTest(publish=publish.__name__):
                rename, calls = self.staged_rename(10**6)
                with patch.object(common, "WINDOWS", True), patch.object(common, "SHARING_RETRY_SECONDS", 0.05),                         patch.object(Path, "rename", rename), self.assertRaises(PermissionError):
                    publish()
                self.assertGreater(len(calls), 1)
                self.assertFalse(calls[0].exists())
                self.assertEqual([p.name for p in parent.iterdir() if not p.name.startswith(".")], [])
                self.assertEqual(self.leftovers(), [])

    @unittest.skipUnless(os.name == "nt", "real Windows sharing semantics")
    def test_publication_waits_for_open_handle_inside_staged_folder(self):
        holders = []

        def hold(path, seconds, opened):
            with open(path, "rb"):
                opened.set()
                time.sleep(seconds)

        def save(path, value):
            # state.json blocks renaming its folder; a lock file left beside it, scanned for longer,
            # still blocks removing the staging folder after the rename succeeds.
            REAL_SAVE(path, value)
            leftover = Path(path).parent.parent / ".scanned.lock"
            leftover.touch()
            for held, seconds in ((Path(path), 0.3), (leftover, 0.6)):
                opened = threading.Event()
                holder = threading.Thread(target=hold, args=(held, seconds, opened))
                holder.start()
                holders.append(holder)
                opened.wait()
        for publish in (self.publish_project, self.publish_web_batch):
            with self.subTest(publish=publish.__name__):
                try:
                    with patch.object(projects_mod, "save", save):
                        folder = publish()
                finally:
                    for holder in holders:
                        holder.join()
                self.assertEqual(projects_mod.read_project(folder)["phase"], "bibliography_review")
                self.assertEqual(self.leftovers(), [])


if __name__ == "__main__":
    unittest.main()
