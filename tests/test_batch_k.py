import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research_app import workflow


FIXTURES = Path(__file__).with_name("fixtures")
TASK = {"language": "zh"}


def fixture(name):
    return json.loads((FIXTURES / f"batch-k-{name}.json").read_text(encoding="utf-8"))


class StepThreeRegressions(unittest.TestCase):
    def test_empty_section_is_redrafted_with_the_same_context(self):
        saved = fixture("empty-section")
        evidence = saved["evidence"]
        source = "sources/report.docx"
        claim = "甲机构预计产量增长。"
        for eid, row in evidence.items():
            row.update(id=eid, source=source, location=eid, quote=claim, summary=claim)
        eid = next(iter(evidence))
        revised = {"blocks": [{"kind": "paragraph", "claims": [{"text": claim, "evidence_ids": [eid]}]}]}
        payload = {"section": "产量前景", "evidence": evidence, "outline": ["产量前景"]}
        calls = []

        def model(prompt, data):
            self.assertEqual(prompt, "Draft the assigned section")
            self.assertEqual({key: data[key] for key in payload}, payload)
            calls.append(data["validation_feedback"])
            return saved["draft"] if len(calls) == 1 else revised

        with TemporaryDirectory() as temp:
            result = workflow.build_unit(model, Path(temp), TASK, evidence, {source: {"fields": {}}},
                                         "Draft the assigned section", payload, section_title=payload["section"],
                                         section_number=3, max_repairs=1)
        self.assertEqual(result["draft"]["blocks"], revised["blocks"])
        self.assertEqual(len(calls), 2)
        self.assertIn("section 3", calls[1])
        self.assertIn("10 required", calls[1])

    def test_empty_section_after_redraft_is_blocked_with_the_result(self):
        saved = fixture("empty-section")
        evidence = {eid: dict(row, summary="产量前景") for eid, row in saved["evidence"].items()}
        payload = {"section": "产量前景", "evidence": evidence}
        calls = []

        def model(prompt, data):
            calls.append(prompt)
            if prompt == "Draft the assigned section":
                return saved["draft"]
            return {"replacements": [], "additions": []}

        with TemporaryDirectory() as temp:
            with self.assertRaisesRegex(workflow.SynthesisDefect, r"section 3.*10 required.*redraft.*no body"):
                workflow.build_unit(model, Path(temp), TASK, evidence, {}, "Draft the assigned section",
                                    payload, section_title=payload["section"], section_number=3)
        self.assertEqual(calls, ["Draft the assigned section"] * 2)

    def test_chart_period_type_survives_the_final_slice(self):
        saved = fixture("chart-periods")
        header, tail = saved["chunks"]
        self.assertTrue(tail["location"].endswith("/chars 683-783"))
        for atom in saved["atoms"]:
            with self.subTest(evidence=atom["id"], period=atom["reference_period"]):
                expected = {"e": "估计数据", "f": "预测数据"}.get(atom["reference_period"][-1])
                edited = workflow.validate.host_context(atom, tail, [header, tail])
                self.assertEqual(edited["relation_anchors"][0]["chunk_id"], header["chunk_id"])
                self.assertEqual(edited["reference_period"], atom["reference_period"])
                if expected:
                    self.assertEqual(edited["information_type"], "预测/估计数据")
                    self.assertEqual(edited["information_subtype"], expected)
                else:
                    self.assertEqual(edited["information_type"], "事实数据")
                    self.assertEqual(edited["information_subtype"], atom["information_subtype"])
        estimate = next(atom for atom in saved["atoms"] if atom["reference_period"] == "2026e")
        mislabeled = dict(estimate, reference_period="2025", information_type="预测/估计数据",
                          information_subtype="预测数据")
        corrected = workflow.validate.host_context(mislabeled, tail, [header, tail])
        self.assertEqual((corrected["reference_period"], corrected["information_subtype"]), ("2026e", "估计数据"))

    def validate_statement(self, statement, refs, evidence):
        draft = {"blocks": [{"kind": "paragraph", "claims": [{"text": statement, "evidence_ids": refs}]}]}
        source = next(iter(evidence.values()))["source"]
        return workflow.validate_draft(draft, evidence, TASK, {source: {"fields": {}}}, section_title="产量前景")

    def test_same_value_from_two_institutions_needs_both_citations(self):
        saved = fixture("institution-claim")
        claim, evidence = saved["claim"], saved["evidence"]
        with self.assertRaisesRegex(workflow.SynthesisDefect, r"S001.*Emirates NBD"):
            self.validate_statement(claim["statement"], claim["evidence_ids"], evidence)
        self.validate_statement(claim["statement"], list(evidence), evidence)
        single = "世界银行预计阿联酋2027年石油日产能将达到500万桶。"
        self.validate_statement(single, claim["evidence_ids"], evidence)

    def test_both_citations_cannot_cover_wrong_period_or_indicator(self):
        saved = fixture("institution-claim")
        statement, evidence = saved["claim"]["statement"], saved["evidence"]
        nbd = evidence["E04ababa6106c67a9dc308a71"]
        nbd["relation_anchors"] = [{"quote": "2026年为比较基期。"}]
        for altered in (statement.replace("届时", "2026年"),
                        statement.replace("日产能达到", "石油日产量目标水平为")):
            with self.subTest(statement=altered):
                with self.assertRaisesRegex(workflow.SynthesisDefect, r"S001.*世界银行"):
                    self.validate_statement(altered, list(evidence), evidence)

    def test_same_value_in_joint_or_elliptical_comparison_requires_both_sources(self):
        saved = fixture("institution-claim")
        refs, evidence = saved["claim"]["evidence_ids"], saved["evidence"]
        for text in ("Emirates NBD和世界银行均预计届时为500万桶。",
                     "据Emirates NBD，届时为500万桶，世界银行则为500万桶。"):
            with self.subTest(statement=text):
                with self.assertRaisesRegex(workflow.SynthesisDefect, r"S001.*Emirates NBD"):
                    self.validate_statement(text, refs, evidence)
                self.validate_statement(text, list(evidence), evidence)

    def test_metric_nearest_the_amount_takes_precedence_over_background(self):
        saved = fixture("institution-claim")
        statement, evidence = saved["claim"]["statement"], saved["evidence"]
        evidence[saved["claim"]["evidence_ids"][0]]["indicator"] = "石油日产能"
        text = statement.replace("届时日产能", "石油日产量目标水平的变化将推动届时石油日产能")
        self.validate_statement(text, list(evidence), evidence)
