from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
import time
import unittest
from research_app import collaboration as c

ISSUE = dict(severity="critical", target="E1", problem="Wrong year", evidence="2027", suggestion="Correct year")


class CollaborationTests(unittest.TestCase):
    def test_independent_parallel_reviews_and_resume(self):
        barrier = Barrier(2, timeout=2)
        calls = []
        def model(prompt, payload):
            calls.append(prompt)
            if prompt.startswith("COLLABORATION independent"):
                self.assertNotIn("issues", payload)
                barrier.wait()
                return {"issues": []}
            return {"year": 2027}
        with TemporaryDirectory() as temp:
            kwargs = dict(stage="test", checkpoint=Path(temp))
            self.assertEqual(c.run(model, "produce", {"source": "2027"}, **kwargs), {"year": 2027})
            self.assertEqual(len(calls), 3)
            self.assertEqual(c.run(lambda *_: self.fail("cache miss"), "produce", {"source": "2027"}, **kwargs), {"year": 2027})

    def model(self, *, reject=False, unresolved=False):
        def model(prompt, payload):
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": [ISSUE] if "source fidelity" in prompt else []}
            if prompt.startswith("COLLABORATION cross"):
                return {"opinions": {key: dict(status="support", reason="Source confirms") for key in payload["issues"]}}
            if prompt.startswith("COLLABORATION main"):
                return {"result": {"year": 2027}, "decisions": {key: dict(status="reject" if reject else "accept", reason="Source") for key in payload["issues"]}}
            if prompt.startswith("COLLABORATION targeted"):
                return {"checks": {key: dict(status="unresolved" if unresolved else "resolved", reason="Source") for key in payload["issues"]}}
            return {"year": 2026}
        return model

    def test_material_issue_corrected_and_verified(self):
        self.assertEqual(c.run(self.model(), "produce", {}, stage="test"), {"year": 2027})

    def test_critical_rejection_blocks(self):
        with self.assertRaises(c.ReviewBlocked):
            c.run(self.model(reject=True), "produce", {}, stage="test")

    def test_unresolved_issue_blocks(self):
        with self.assertRaises(c.ReviewBlocked):
            c.run(self.model(unresolved=True), "produce", {}, stage="test")

    def test_invalid_review_blocks(self):
        with self.assertRaises(c.ReviewBlocked):
            c.run(lambda *_: {"year": 2027}, "produce", {}, stage="test")

    def test_bounded_transport(self):
        active = peak = 0
        lock = Lock()
        def model():
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(.02)
            with lock:
                active -= 1
        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(lambda _: c.bounded(model)(), range(12)))
        self.assertEqual(peak, 4)

    def test_tampered_checkpoint_blocks(self):
        with TemporaryDirectory() as temp:
            kwargs = dict(stage="test", checkpoint=Path(temp))
            c.run(self.model(), "produce", {}, **kwargs)
            path = next(Path(temp).rglob("draft.json"))
            path.write_text('{"payload":{},"checksum":"bad"}')
            with self.assertRaises(c.ReviewBlocked):
                c.run(self.model(), "produce", {}, **kwargs)
