"""Global comparison reuses the existing semantic decision contract."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from research_app import library_changes, library_increments, storage


class SharedIncrements(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = storage.open_library(self.root / "research.db")
        self.addCleanup(self.db.close)

    def atom(self, key, summary, *, body=None, period="2026", value="6.5"):
        path = "sources/" + key + ".txt"
        digest = "sha256:" + key
        atom = dict(id="E" + key, claim_id="C" + key, source_id="D" + key, source=path,
                    source_hash=digest, summary=summary, quote=summary, subjects=["石油经济"],
                    indicator="石油GDP增速", reference_period=period, value=value,
                    geography="阿联酋", original_institution="机构A")
        return atom, {"body_hash": body or key}

    def add(self, atom, metadata):
        storage.add_source(self.db, atom["source_id"], atom["source_hash"], atom["source"],
                           metadata, [])
        return storage.put_atom(self.db, atom["source_hash"], atom)

    def assess(self, atom, metadata, generate):
        entries = {atom["source_id"]: {"versions": {atom["source_hash"]: metadata}}}
        return library_increments.assess(self.db, {atom["id"]: atom}, entries, generate,
                                         self.root / "checkpoint")

    def test_exact_body_duplicate_requires_no_model(self):
        first, meta = self.atom("one", "石油GDP预计增长6.5%", body="same")
        with storage.transaction(self.db):
            old = self.add(first, meta)
        second, meta = self.atom("two", first["summary"], body="same")
        def no_model(*args):
            raise AssertionError("exact body duplicate called AI")
        decisions, metrics = self.assess(second, meta, no_model)
        row, = decisions.values()
        self.assertEqual(row["relation"], "duplicate")
        self.assertEqual(row["related_ids"][0]["version_hash"], old)
        self.assertEqual(metrics["model_calls"], 0)
        with storage.transaction(self.db):
            self.add(second, meta)
            library_increments.save(self.db, decisions)
        with closing(storage.open_library(self.root / "restored.db")) as restored:
            for batch in library_changes.batches_after(self.db, 0):
                library_changes.apply(restored, batch)
            self.assertEqual(restored.execute("SELECT * FROM increments").fetchall(),
                             self.db.execute("SELECT * FROM increments").fetchall())

    def test_update_uses_earlier_version(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        with storage.transaction(self.db):
            old = self.add(first, meta)
        second, meta = self.atom("two", "2027年石油GDP增速7.2%", period="2027", value="7.2")
        def generate(prompt, payload):
            eid, target = next(iter(payload["targets"].items()))
            self.assertTrue(target["complete"])
            self.assertIn(old, target["candidates"])
            return {"decisions": {eid: {"relation": "update", "related_ids": [old],
                                       "increment": "新增2027年观测", "reason": "期间更新"}}}
        decisions, metrics = self.assess(second, meta, generate)
        self.assertEqual(next(iter(decisions.values()))["relation"], "update")
        self.assertEqual(metrics["model_calls"], 1)

    def test_large_corpus_does_not_claim_complete_coverage(self):
        with storage.transaction(self.db):
            for i in range(library_increments.POOL + 20):
                atom, meta = self.atom(str(i), "其他无关报道")
                atom.update(subjects=["其他"], indicator="其他", geography="其他", original_institution="其他")
                self.add(atom, meta)
        target, meta = self.atom("target", "石油GDP预计增长6.5%")
        def generate(prompt, payload):
            return {"decisions": {eid: {"relation": "pending", "related_ids": [], "increment": "",
                                         "reason": "候选覆盖不足"}
                                  for eid in payload["targets"]}}
        decisions, _ = self.assess(target, meta, generate)
        row, = decisions.values()
        self.assertEqual(row["relation"], "pending")
        self.assertLess(row["compared"], row["eligible"])


if __name__ == "__main__":
    unittest.main()
