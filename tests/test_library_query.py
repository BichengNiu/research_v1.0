"""Shared SQLite search: exact semantics, derived index and replay."""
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

    def test_all_terms_pagination_count_and_scope_versions(self):
        with storage.transaction(self.db):
            self.add("D1", "石油产量增加", geography="UAE")
            self.add("D2", "产量上升", geography="阿联酋", book={"title": {"value": "石油报告"}})
            self.add("D3", "石油价格上升", geography="阿联酋")
            self.add("D4", "产量上升", geography="XUAEX")
        for query in ("石油 产量", "石油、产量", "阿联酋 产量", "阿联酋，产量", "United Arab Emirates 产量"):
            with self.subTest(query=query):
                rows = search.query_library(self.db, query=query)
                self.assertEqual([r["claim_id"] for _, r in rows], ["D1", "D2"])
                self.assertEqual(search.count_library(self.db, query=query), 2)
                self.assertEqual(search.query_library_versions(self.db, query=query), [v for v, _ in rows])
                self.assertEqual(search.query_library(self.db, query=query, limit=1, offset=1), rows[1:])

    def test_large_queries_preserve_all_terms_short_terms_and_aliases(self):
        words = [f"token{i:04d}" for i in range(1000)]
        short_words = [chr(0x4e00 + i) for i in range(1000)]
        with storage.transaction(self.db):
            self.add("D1", " ".join(words) + " 石油产量", geography="UAE")
            self.add("D2", " ".join(words[:-1]) + " 石油产量", geography="XUAEX")
            self.add("D3", " ".join(words) + " 石油产量", geography="XUAEX")
            self.add("D4", "".join(short_words))
        cases = ((" ".join(words), ["D1", "D3"]),
                 (" ".join(["石油"] * 1000), ["D1", "D2", "D3"]),
                 (" ".join(words + ["石油", "产量", "阿联酋"]), ["D1"]),
                 (" ".join(short_words), ["D4"]))
        for query, expected in cases:
            with self.subTest(query_length=len(query)):
                rows = search.query_library(self.db, query=query)
                self.assertEqual([row["claim_id"] for _, row in rows], expected)
                self.assertEqual(search.count_library(self.db, query=query), len(expected))
                self.assertEqual(search.query_library_versions(self.db, query=query), [v for v, _ in rows])
        self.assertEqual(search.count_library(self.db, query=" ".join(words + ["不存在"])), 0)

    def test_joined_han_latin_search_and_literal_punctuation(self):
        with storage.transaction(self.db):
            self.add("D1", "GDP 增长与 1,000 桶石油产量", geography="UAE")
            self.add("D2", "阿联酋石油产量")
        for query in ("阿联酋GDP", "阿联酋，GDP", "阿联酋 GDP"):
            with self.subTest(query=query):
                rows = search.query_library(self.db, query=query)
                self.assertEqual([row["claim_id"] for _, row in rows], ["D1"])
                self.assertEqual(search.count_library(self.db, query=query), 1)
                self.assertEqual(search.query_library_versions(self.db, query=query), [v for v, _ in rows])
        self.assertEqual(search.count_library(self.db, query="1,000"), 1)
        self.assertEqual(search.count_library(self.db, query="石油,产量"), 0)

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
