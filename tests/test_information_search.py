import copy
import unittest

from research_app.search import filter_information, matches_information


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

    def find(self, query, **kwargs):
        return [r["id"] for r in filter_information(self.rows, query=query, labels=self.labels,
                                                      books=self.books, **kwargs)]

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

    def test_acronym_does_not_match_other_word(self):
        row = dict(self.rows[0], subjects=[], geography=None, original_institution="XIMFX")
        self.assertFalse(matches_information(row, "IMF"))

    def test_source_metadata(self):
        for query in ("能源报告.pdf", "World   Economic Outlook", "Example Author"):
            self.assertEqual(self.find(query), ["E001"])
        self.assertEqual(self.find("Example Ministry"), ["E002"])

    def test_combined_filters(self):
        self.assertEqual(self.find("UAE", category="预测/估计数据", subtype="预测数据",
                                   source="sources/a.txt", period="2026", subject="阿联酋"), ["E001"])
        self.assertEqual(self.find("UAE", category="事实事件"), [])
        self.assertEqual(self.find("", period="unknown"), ["E002"])
        self.assertEqual(self.find("", subtype="行动"), ["E002"])

    def test_advanced_time_institution_origin_and_verification_filters(self):
        context = {"judgments": {"E002": {"status": "verified"}},
                   "origins": {"E002": {"origin_id": "O001", "origin_reference": "Original release"}}}
        self.assertEqual(self.find("", event_time="2026-12-01"), ["E002"])
        self.assertEqual(self.find("", institution="Example Author"), ["E001"])
        self.assertEqual(self.find("", institution="Example Ministry", verification_status="verified",
                                   origin="O001", verification=context), ["E002"])
        self.assertEqual(self.find("Original release", verification=context), ["E002"])
        self.assertEqual(self.find("", verification_status="unverified", verification=context), ["E001"])

    def test_empty_query_and_no_mutation(self):
        before = copy.deepcopy(self.rows)
        self.assertEqual(self.find("  "), ["E001", "E002"])
        self.assertEqual(self.find("不存在的信息"), [])
        self.assertEqual(self.rows, before)


if __name__ == "__main__":
    unittest.main()
