"""Shared data management and explicit verification with real accepted Retrieve atoms."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from research_app import library_admin as admin, library_ingest, search, storage
from research_app import host
from research_app import projects as projects_mod
from test_synthesize import retrieval


class SharedAdministration(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        with patch.object(host, "model", return_value={"fields": {}}):
            folder, _ = library_ingest.initialize_batch(self.root, [
                ("a.txt", "机构A预计2026年石油GDP增长6.5%。\n机构A认为石油增产是增长动力。".encode()),
                ("b.txt", "机构B预计2026年石油GDP增长7.2%。\n机构B认为生产配额放宽促进产出增长。".encode()),
            ], provider="deepseek", api_key="test", credential_secret="test")
        retrieval(folder, "fixture")
        state = projects_mod.read_project(folder)
        state.update(phase="evidence_review", catalog_run="fixture-catalog")
        projects_mod.save(folder / "state.json", state)
        def compare(prompt, payload):
            return {eid: dict(relation="pending", related_ids=[], increment="", reason="模拟判断")
                                  for eid in payload["targets"]}
        library_ingest.publish_batch(self.root, folder, compare)
        self.db = storage.open_library(self.root / "research.db")
        self.addCleanup(self.db.close)
        self.rows = search.query_library(self.db)
        self.first, self.second = [next((v, a) for v, a in self.rows if a["original_institution"] == org and a["value"])
                                   for org in ("机构A", "机构B")]

    def test_bibliography_deactivate_restore_and_frozen_atom(self):
        version, atom = self.first
        with storage.transaction(self.db):
            self.db.execute("INSERT INTO projects VALUES ('P','project','question')")
            storage.freeze_selection(self.db, "P", "R", [version])
        admin.update_book(self.db, atom["source_hash"], {"title": "人工修订标题"}, "report", "核对书目")
        self.assertTrue(search.query_library(self.db, query="人工修订标题"))
        admin.set_source_active(self.db, atom["source_id"], None)
        self.assertFalse(search.query_library(self.db, source=atom["source"]))
        self.assertEqual(storage.selected_atoms(self.db, "P", "R"), [atom])
        admin.set_source_active(self.db, atom["source_id"], atom["source_hash"])
        self.assertTrue(search.query_library(self.db, source=atom["source"]))

    def test_source_anchored_revision_and_withdrawal(self):
        version, atom = self.first
        with self.assertRaises(ValueError):
            admin.revise_atom(self.db, version, {"value": "99"}, "invalid")
        with self.assertRaises(ValueError):
            admin.revise_atom(self.db, version, {"quote": "未经原件核验的引文"}, "不可修改原始引文")
        new = admin.revise_atom(self.db, version, {"summary": "机构A预测2026年石油GDP增长6.5%。"}, "措辞修订")
        self.assertNotEqual(new, version)
        corrected = admin.read_atom(self.db, new)
        self.assertEqual(corrected["claim_id"], atom["claim_id"])
        self.assertEqual(admin.read_atom(self.db, version), atom)
        with self.assertRaises(ValueError):
            admin.withdraw_atom(self.db, version, "stale")
        admin.withdraw_atom(self.db, new, "撤回当前信息")
        self.assertNotIn(corrected, storage.current_atoms(self.db))
        self.assertEqual(self.db.execute("SELECT count(*) FROM atom_revisions").fetchone(), (2,))

    def test_summary_revision_keeps_identity(self):
        version, atom = self.first
        self.assertEqual(admin.revise_atom(self.db, version, {"summary": atom["summary"]}, "不变"), version)
        with self.assertRaises(ValueError):
            admin.revise_atom(self.db, version, {"summary": ""}, "空摘要")
        admin.revise_atom(self.db, version, {"summary": "机构A预测2026年石油GDP增长6.5%。"}, "修订")

    def test_copied_body_cannot_verify(self):
        first, a = self.first
        second, b = self.second
        _, _, metadata = admin.source_version(self.db, b["source_hash"])
        metadata["body_hash"] = admin.source_version(self.db, a["source_hash"])[2]["body_hash"]
        with storage.transaction(self.db):
            self.db.execute("UPDATE source_versions SET metadata=? WHERE hash=?",
                            (storage.encode(metadata), b["source_hash"]))
        with self.assertRaisesRegex(ValueError, "copied"):
            admin.record_verification(self.db, first, "verified", [second], [], "副本不是独立证据")

    def test_verification_context_batches_reads_and_deduplicates_events(self):
        first, a = self.first
        second, b = self.second
        event = admin.record_origin(self.db, [first, second], "同一原始发布", "研究者确认同源")
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            atoms, by_id = admin.evidence_map(self.db, [second, first])
            records = admin.records_for(self.db, [second, first])
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(list(atoms), [second, first])
        self.assertEqual(by_id, {b["id"]: b, a["id"]: a})
        self.assertEqual(records, [event])
        self.assertEqual(sum(sql.startswith("SELECT") for sql in statements), 2)
        self.assertEqual(admin.evidence_map(self.db, []), ({}, {}))
        self.assertEqual(admin.records_for(self.db, []), [])
        with self.assertRaisesRegex(ValueError, "unknown evidence version"):
            admin.evidence_map(self.db, [first, "missing"])
        with self.assertRaisesRegex(ValueError, "duplicate evidence versions"):
            admin.evidence_map(self.db, [first, first])

    def test_origin_invalidates_verification_and_survives_snapshot(self):
        first, a = self.first
        second, b = self.second
        event = admin.record_verification(self.db, first, "contradicted", [], [second], "两份预测存在差异")
        self.assertEqual(admin.verification_context(self.db, [first, second])["judgments"][a["id"]]["id"], event["id"])
        admin.record_origin(self.db, [first, second], "同一原始发布", "研究者确认同源")
        context = admin.verification_context(self.db, [first, second])
        self.assertFalse(context["judgments"])
        self.assertEqual(len(context["origins"]), 2)
        with self.assertRaises(ValueError):
            admin.record_verification(self.db, first, "verified", [second], [], "同源不应独立证实")
        snapshot = storage.backup_library(self.db, self.root / "restored.db")
        with closing(storage.open_library(snapshot)) as restored:
            self.assertEqual(admin.verification_context(restored, [first, second]), context)


if __name__ == "__main__":
    unittest.main()
