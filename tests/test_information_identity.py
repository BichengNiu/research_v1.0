"""Identity, provenance directory and one-time migration regressions."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_synthesize import project, retrieval
import common
import information
import retrieve
import validate
from research_app import workflow


class InformationIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = project(Path(self.tmp.name) / "project")
        retrieval(self.root, "old")
        self.plan, _, self.atoms, _ = retrieve.read_publication(self.root, "old-catalog")
        self.job = self.plan["jobs"][0]
        self.lib = self.root / "library"
        self.path = retrieve.evidence_path(self.lib, self.job)

    def test_ids_and_directory(self):
        directory = common.load_record(self.lib / "sources.json")["sources"]
        for atom in self.atoms.values():
            sid = information.source_id(atom["source"])
            self.assertEqual(atom["source_id"], sid)
            self.assertIn(atom["source_hash"], directory[sid]["versions"])
            self.assertEqual(directory[sid]["current_hash"], atom["source_hash"])
            self.assertIsNone(atom["origin_id"])
            self.assertEqual(atom["id"], validate.evidence_id(atom))
        self.assertEqual(len({e["claim_id"] for e in self.atoms.values()}), len(self.atoms))

    def test_accepted_bibliography_preserves_provenance(self):
        doc = retrieve.read_parse(self.lib, self.job)
        source = doc["source"]
        metadata = {"fields": {"title": {"value": "Original title", "source": "line 1", "status": "已确认"}},
                    "confirmed": True, "source_type": "report"}
        information.register_sources(self.lib, self.plan["inventory"], {source: doc}, books={source: metadata})
        books = information.source_books(self.root, self.atoms)
        self.assertEqual(books[source]["fields"]["title"], metadata["fields"]["title"])

    def test_source_quote_survives_registration_and_synthesis(self):
        doc = retrieve.read_parse(self.lib, self.job)
        source = doc["source"]
        quote = doc["chunks"][0]["text"]
        publisher = quote[:3]
        field = dict(value=publisher, source=doc["chunks"][0]["location"],
                     status="原件提取", quote=quote)
        book = dict(fields={"publisher": field}, confirmed=True, source_type="report")
        information.register_sources(self.lib, self.plan["inventory"], {source: doc}, books={source: book})
        books = information.source_books(self.root, self.atoms)
        self.assertEqual(books[source]["fields"]["publisher"], field)
        self.assertEqual(workflow.synthesis_source_context(self.atoms, books),
                         {source: {"publisher": {"value": publisher, "quote": quote}}})

    def test_source_version_change_retains_identity(self):
        sid = information.source_id("sources/a.txt")
        before = common.load_record(self.lib / "sources.json")["sources"][sid]["current_hash"]
        path = self.root / "sources/a.txt"
        path.write_text(path.read_text(encoding="utf-8").replace("6.5%", "7.2%"), encoding="utf-8")
        retrieval(self.root, "new")
        entry = common.load_record(self.lib / "sources.json")["sources"][sid]
        self.assertNotEqual(entry["current_hash"], before)
        self.assertIn(before, entry["versions"])
        self.assertEqual(entry["versions"][entry["current_hash"]]["supersedes"], before)
        self.assertEqual(retrieve.read_publication(self.root, "old-catalog")[2], self.atoms)

    def test_explicit_wording_correction(self):
        prior = common.load_record(self.path)
        atom = prior["evidence"][0]
        changed = {k: v for k, v in atom.items() if k not in information.IDENTITY_FIELDS}
        changed["summary"] = "机构A预测石油GDP在2026年增长6.5%。"
        changed["id"] = validate.evidence_id(changed)
        bundle = dict(prior, evidence=[changed, *prior["evidence"][1:]])
        bundle["reviews"] = [
            dict(row, first_pass=dict(row["first_pass"], candidates=[changed["id"] if x == atom["id"] else x for x in row["first_pass"]["candidates"]]),
                 second_pass=dict(row["second_pass"], candidates=[changed["id"] if x == atom["id"] else x for x in row["second_pass"]["candidates"]]),
                 final_ids=[changed["id"] if x == atom["id"] else x for x in row["final_ids"]])
            for row in prior["reviews"]
        ]
        j = next(j for j in retrieve.plan(self.root, "correct", correct=[self.job["key"]])["jobs"] if j["key"] == self.job["key"])
        links = {changed["id"]: atom["id"]}
        retrieve.commit(self.root, "correct", j["key"], bundle, claim_links=links)
        retrieve.finish(self.root, "correct")
        result = retrieve.read_publication(self.root, "correct")[2][changed["id"]]
        self.assertEqual(result["claim_id"], atom["claim_id"])
        self.assertNotEqual(result["id"], atom["id"])
        self.assertEqual(retrieve.read_publication(self.root, "old-catalog")[2], self.atoms)

    def test_ambiguous_or_changed_claims_not_merged(self):
        prior = common.load_record(self.path)
        old = prior["evidence"][0]
        new = {k: v for k, v in old.items() if k not in information.IDENTITY_FIELDS}
        new["summary"] = "A different assertion from the same source quotation."
        new["id"] = validate.evidence_id(new)
        fresh = information.identify({"evidence": [new]}, prior)["evidence"][0]
        self.assertNotEqual(fresh["claim_id"], old["claim_id"])
        with self.assertRaisesRegex(ValueError, "anchored semantic"):
            information.identify({"evidence": [dict(new, value="8")]}, prior, {new["id"]: old["id"]})
        with self.assertRaisesRegex(ValueError, "nonexclusive"):
            information.identify({"evidence": [new, old]}, prior, {new["id"]: old["id"]})

    def test_missing_identity_cache_is_not_migrated(self):
        bundle = common.load_record(self.path)
        bare = dict(bundle, evidence=[{k: v for k, v in e.items() if k not in information.IDENTITY_FIELDS}
                                     for e in bundle["evidence"]])
        common.save_record(self.path, bare, overwrite=True)
        frozen = common.file_digest(self.root / "output/old-catalog/evidence.jsonl")[0]
        (self.lib / "sources.json").unlink()
        plan = retrieve.plan(self.root, "new-scan")
        self.assertEqual(plan["jobs"][0]["action"], "scan")
        self.assertEqual(plan["metrics"]["quarantined"], 1)
        self.assertFalse(self.path.exists())
        self.assertEqual(common.file_digest(self.root / "output/old-catalog/evidence.jsonl")[0], frozen)


if __name__ == "__main__":
    unittest.main()
