import copy
import unittest

from unittest.mock import patch

from research_app import search
from research_app.search import matches_information


class InformationSearch(unittest.TestCase):
    def setUp(self):
        self.rows = [
            dict(id="E001", source="sources/a.txt", summary="预计经济增长", quote="增长 ７.２％",
                 subjects=["阿联酋"], geography="UAE", indicator="石油GDP增速",
                 information_type="预测/估计数据", information_subtype="预测数据",
                 reference_period="2026", original_institution="IMF", attribute_tags=["能源"],
                 basis="实际价格", qualifier="预测", event_time=None),
            dict(id="E002", source="sources/b.txt", summary="签署合作协议", quote="宣布签约",
                 subjects=["ADNOC"], information_type="事实事件", information_subtype="行动",
                 reference_period=None, geography=None, event_time="2026-12-01",
                 web_source={"title": "Official release", "publisher": "Example Ministry"}),
        ]
        self.labels = {"sources/a.txt": "能源报告.pdf"}
        self.books = {"sources/a.txt": {"fields": {"title": {"value": "World Economic Outlook"},
                                                  "author": {"value": "Example Author"}}}}

    def find(self, query):
        return [r["id"] for r in self.rows
                if matches_information(r, query, source_label=self.labels.get(r["source"], ""),
                                       book=self.books.get(r["source"]))]

    def test_search_existing_structured_fields(self):
        for query in ("石油GDP", "能源", "实际价格", "预测数据", "2026", "7.2%"):
            with self.subTest(query=query):
                self.assertIn("E001", self.find(query))
        self.assertEqual(self.find("2026-12-01"), ["E002"])

    def test_aliases_and_normalization(self):
        for query in ("ＵＡＥ", "阿拉伯联合酋长国", "United Arab Emirates", "国际货币基金组织"):
            with self.subTest(query=query):
                self.assertEqual(self.find(query), ["E001"])
        self.assertEqual(self.find("阿布扎比国家石油公司"), ["E002"])

    def test_alias_miss_normalizes_each_field_once(self):
        row = dict(self.rows[1], subjects=[], summary="No match", quote="No match")
        parts = search.search_parts(row)
        with patch.object(search, "normalize", wraps=search.normalize) as normalized:
            self.assertFalse(matches_information(row, "UAE"))
        self.assertEqual(normalized.call_count, len(parts) + 1)

    def test_acronym_does_not_match_other_word(self):
        row = dict(self.rows[0], subjects=[], geography=None, original_institution="XIMFX")
        self.assertFalse(matches_information(row, "IMF"))

    def test_all_terms_across_fields_and_multiword_aliases(self):
        row = dict(summary="GDP 增长", geography="UAE")
        for query in ("阿联酋 GDP", "United Arab Emirates GDP", "GDP　阿联酋"):
            with self.subTest(query=query):
                self.assertTrue(matches_information(row, query))
        self.assertFalse(matches_information(row, "阿联酋 GDP 石油"))
        self.assertFalse(matches_information(dict(summary="XUAEX GDP"), "阿联酋 GDP"))

    def test_query_token_boundaries(self):
        cases = {
            "阿联酋GDP": ["阿联酋", "gdp"], "GDP阿联酋": ["gdp", "阿联酋"],
            "阿联酋，GDP": ["阿联酋", "gdp"], "石油、产量": ["石油", "产量"],
            "A股": ["a股"], "X射线": ["x射线"], "非OPEC": ["非opec"],
            "5G": ["5g"], "2026年": ["2026年"], "5月": ["5月"],
            "1,000": ["1,000"], "石油-产量": ["石油-产量"],
            "石油+产量": ["石油+产量"], "石油/产量": ["石油/产量"],
            "économie增长": ["économie", "增长"], "𠀀国GDP": ["𠀀国", "gdp"],
            "United Arab Emirates": ["united arab emirates"],
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(search.query_terms(query), expected)
        row = dict(summary="GDP 产量", geography="UAE", subjects=["石油"])
        for query in ("阿联酋GDP", "阿联酋，GDP", "石油、产量"):
            self.assertTrue(matches_information(row, query))

    def test_source_metadata(self):
        for query in ("能源报告.pdf", "World   Economic Outlook", "Example Author"):
            self.assertEqual(self.find(query), ["E001"])
        self.assertEqual(self.find("Example Ministry"), ["E002"])

    def test_empty_query_and_no_mutation(self):
        before = copy.deepcopy(self.rows)
        self.assertEqual(self.find("  "), ["E001", "E002"])
        self.assertEqual(self.find("不存在的信息"), [])
        self.assertEqual(self.rows, before)


if __name__ == "__main__":
    unittest.main()
