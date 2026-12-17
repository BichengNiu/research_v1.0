"""Shared SQLite search: exact semantics, derived index and replay."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch

from research_app import search, storage


class LibraryQuery(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = storage.open_library(self.root / "research.db")
        self.addCleanup(self.db.close)

    def add(self, key, summary, *, book=None, **fields):
        digest = "sha256:" + key
        path = "sources/" + key + ".txt"
        storage.add_source(self.db, key, digest, path,
                           {"bibliography": book or {}})
        atom = dict(source_id=key, claim_id=key, source=path, summary=summary, quote=summary,
                    subjects=["经济"], information_type="事实事件", information_subtype="客观状态",
                    **fields)
        return storage.put_atom(self.db, digest, atom)

    def test_search_alias_chinese_short_phrase_and_metadata(self):
        with storage.transaction(self.db):
            self.add("D1", "阿联酋经济增长", geography="阿联酋", attribute_tags=["能源", "国际贸易"],
                     book={"title": {"value": "年度经济报告"}, "date": {"value": "2026"},
                           "publisher": {"value": "统计机构"}})
            self.add("D2", "The UAE economy grew", geography="United Arab Emirates")
            self.add("D3", "Aquaexperience")
        ids = lambda **kw: [row["claim_id"] for _, row in search.query_library(self.db, **kw)]
        self.assertEqual(ids(query="uae"), ["D1", "D2"])
        self.assertEqual(ids(query="经济", tag="能源"), ["D1"])
        self.assertEqual(ids(query="经济", tag="国际贸易"), ["D1"])
        self.assertEqual(ids(query="年度经济报告", published="2026", institution="统计机构"), ["D1"])
        self.assertEqual(ids(query="阿联酋经济"), ["D1"])
        self.assertEqual(ids(query="阿联酋", limit=1, offset=1), ["D2"])
        self.assertEqual(ids(query="unrelated"), [])

    def test_version_projection_matches_evidence_order_and_filters(self):
        with storage.transaction(self.db):
            self.add("D2", "The UAE economy")
            self.add("D1", "阿联酋经济", attribute_tags=["能源"])
            self.add("D3", "Other information")
        expected = [version for version, _ in search.query_library(self.db)]
        with patch.object(search.json, "loads", side_effect=AssertionError("unneeded payload decode")):
            self.assertEqual(search.query_library_versions(self.db), expected)
        for filters in ({"query": "uae"}, {"query": "经济", "tag": "能源"}, {"query": "missing"}):
            with self.subTest(filters=filters):
                self.assertEqual(search.query_library_versions(self.db, **filters),
                                 [version for version, _ in search.query_library(self.db, **filters)])

    def test_relation_filter_precedes_pagination(self):
        with storage.transaction(self.db):
            self.add("D1", "石油信息")
            v = self.add("D2", "石油更新")
            self.db.execute("INSERT INTO increments VALUES (?,?)",
                            (v, storage.encode({"relation": "update"})))
        self.assertEqual([a["claim_id"] for _, a in search.query_library(
            self.db, query="石油", relation="update", limit=1)], ["D2"])
        self.assertEqual([a["claim_id"] for _, a in search.query_library(
            self.db, relation="pending")], ["D1"])

    def test_index_revision_metadata_delete_and_snapshot(self):
        with storage.transaction(self.db):
            self.add("D1", "Oil production increased")
            self.add("D2", "Technology investment")
        with storage.transaction(self.db):
            atom = storage.current_atoms(self.db)[0]
            atom.update(summary="Oil output corrected", quote="Oil output corrected")
            storage.put_atom(self.db, "sha256:D1", atom)
            self.db.execute("UPDATE source_versions SET metadata=? WHERE hash='sha256:D2'",
                            ('{"bibliography":{"title":{"value":"Artificial intelligence"}}}',))
            self.db.execute("DELETE FROM atoms WHERE claim_id='D1'")
        self.assertFalse(search.query_library(self.db, query="Oil production"))
        self.assertFalse(search.query_library(self.db, query="Oil output"))
        self.assertEqual(len(search.query_library(self.db, query="Artificial intelligence")), 1)
        snapshot = storage.backup_library(self.db, self.root / "restored.db")
        with closing(storage.open_library(snapshot)) as restored:
            self.assertEqual(search.query_library(restored, query="Artificial intelligence"),
                             search.query_library(self.db, query="Artificial intelligence"))
            self.assertEqual(restored.execute("SELECT count(*) FROM atom_search").fetchone(), (1,))

    def test_indexed_lookup_profile(self):
        with storage.transaction(self.db):
            for i in range(1000):
                self.add(f"D{i:04}", "Other information" if i != 432 else "石油出口增长")
        plan = self.db.execute("EXPLAIN QUERY PLAN SELECT rowid FROM atom_search WHERE atom_search MATCH ?",
                               ('"石油出口"',)).fetchall()
        self.assertTrue(any("VIRTUAL TABLE INDEX" in str(row) for row in plan))
        started = perf_counter()
        matches = search.query_library(self.db, query="石油出口")
        elapsed = perf_counter() - started
        self.assertEqual([row["claim_id"] for _, row in matches], ["D0432"])
        print(f"LIBRARY SEARCH 1000 atoms: {elapsed:.6f}s (indexed exact phrase)", flush=True)
        calls = []
        original = search.matches_information
        def counted(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)
        with patch.object(search, "matches_information", side_effect=counted):
            self.assertEqual([row["claim_id"] for _, row in search.query_library(self.db, query="石油")], ["D0432"])
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
