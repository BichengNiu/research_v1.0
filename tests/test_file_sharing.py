"""Atomic JSON writes and reads survive transient Windows sharing denials without losing atomicity."""
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from research_app import workflow

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "research-retrieve" / "scripts"))
import common

REAL_REPLACE = os.replace
REAL_READ_BYTES = Path.read_bytes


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
        workflow.save(self.state, {"n": 0})

    def leftovers(self):
        return sorted(p.name for p in self.state.parent.iterdir() if p != self.state)

    def test_replace_retries_transient_denial_on_windows(self):
        replace, calls = denied(3, REAL_REPLACE)
        with patch.object(common, "WINDOWS", True), patch.object(common.os, "replace", replace):
            workflow.save(self.state, {"n": 1})
        self.assertEqual(len(calls), 4)
        self.assertEqual(workflow.read(self.state), {"n": 1})
        self.assertEqual(self.leftovers(), [])

    def test_replace_denial_past_deadline_raises_and_keeps_old_state(self):
        replace, calls = denied(10**6, REAL_REPLACE)
        with patch.object(common, "WINDOWS", True), patch.object(common, "SHARING_RETRY_SECONDS", 0.05), \
                patch.object(common.os, "replace", replace):
            started = time.monotonic()
            with self.assertRaises(PermissionError):
                workflow.save(self.state, {"n": 1})
        self.assertLess(time.monotonic() - started, 1)
        self.assertGreater(len(calls), 1)
        self.assertEqual(workflow.read(self.state), {"n": 0})
        self.assertEqual(self.leftovers(), [])

    def test_non_windows_permission_error_is_not_retried(self):
        replace, calls = denied(1, REAL_REPLACE)
        with patch.object(common, "WINDOWS", False), patch.object(common.os, "replace", replace),                 self.assertRaises(PermissionError):
            workflow.save(self.state, {"n": 1})
        self.assertEqual(len(calls), 1)
        self.assertEqual(workflow.read(self.state), {"n": 0})

    def test_other_errors_are_not_retried(self):
        calls = []

        def replace(*args):
            calls.append(args)
            raise FileNotFoundError(2, "gone")
        with patch.object(common, "WINDOWS", True), patch.object(common.os, "replace", replace),                 self.assertRaises(FileNotFoundError):
            workflow.save(self.state, {"n": 1})
        self.assertEqual(len(calls), 1)

    def test_read_retries_transient_denial_on_windows(self):
        read_bytes, calls = denied(2, REAL_READ_BYTES)
        with patch.object(common, "WINDOWS", True), patch.object(Path, "read_bytes", read_bytes):
            self.assertEqual(workflow.read(self.state), {"n": 0})
        self.assertEqual(len(calls), 3)

    def test_read_denial_past_deadline_raises(self):
        read_bytes, _ = denied(10**6, REAL_READ_BYTES)
        with patch.object(common, "WINDOWS", True), patch.object(common, "SHARING_RETRY_SECONDS", 0.05), \
                patch.object(Path, "read_bytes", read_bytes), self.assertRaises(PermissionError):
            workflow.read(self.state)


@unittest.skipUnless(os.name == "nt", "real Windows sharing semantics")
class WindowsHandles(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.json"
        workflow.save(self.state, {"n": 0})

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
            workflow.save(self.state, {"n": 1})
        finally:
            reader.join()
        self.assertEqual(workflow.read(self.state), {"n": 1})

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
        threads = [threading.Thread(target=run, args=("save", lambda i=i: workflow.save(
            self.state, {"n": i, "pad": "x" * 4000}))) for i in range(4)]
        threads += [threading.Thread(target=run, args=("read", lambda: workflow.read(self.state)))
                    for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors[:5], [])
        self.assertGreater(counts["save"], 0)
        self.assertGreater(counts["read"], 0)
        self.assertEqual(sorted(p.name for p in self.state.parent.iterdir()), ["state.json"])


if __name__ == "__main__":
    unittest.main()
