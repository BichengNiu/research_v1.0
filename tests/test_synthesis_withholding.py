from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app import host
from research_app.stages.synthesis import draft as drafting
import test_synthesis_repair as fixtures
import test_synthesize as synthesis


class WithholdingTests(unittest.TestCase):
    def setUp(self):
        self.evidence = deepcopy(fixtures.EVIDENCE)
        self.eid = fixtures.IDS[0]
        self.evidence[self.eid].update(quote="2024年进口 100 GWh", value_literal="100", value="100")

    def test_only_unsupported_sentence_is_withheld(self):
        draft = {"blocks": [fixtures.paragraph(
            dict(text="2024年进口100 GWh", evidence_ids=[self.eid]),
            dict(text="2024年进口999 GWh", evidence_ids=[self.eid]))]}
        result, notices = drafting.withhold_invalid(draft, self.evidence, synthesis.TASK, "进出口")
        self.assertEqual(len(result["blocks"][0]["claims"]), 1)
        self.assertIn("999 GWh", notices[0])
        self.assertIn("块 0 项 1", notices[0])
        self.assertEqual(len(draft["blocks"][0]["claims"]), 2)

    def test_only_bad_table_cell_is_withheld(self):
        row = dict(cells=["2024年", "100", "999"], evidence_ids=[self.eid])
        draft = {"blocks": [dict(kind="table", headers=["期间", "进口", "其他"], rows=[row])]}
        result, notices = drafting.withhold_invalid(draft, self.evidence, synthesis.TASK, "进出口")
        self.assertEqual(result["blocks"][0]["rows"][0]["cells"], ["2024年", "100", "—"])
        self.assertIn("列 2：999", notices[0])

    def test_transport_failure_is_not_withheld(self):
        draft = {"blocks": [fixtures.paragraph(fixtures.broken(0))]}
        defect = drafting.SynthesisDefect("bad", blocks={0: ["bad"]})
        with TemporaryDirectory() as temp, \
                patch.object(drafting, "stored_draft", return_value=draft), \
                patch.object(drafting, "validate_draft", side_effect=defect), \
                patch.object(drafting.repair_mod, "targeted_repair", side_effect=host.ModelQuotaError("quota")):
            with self.assertRaises(host.ModelQuotaError):
                drafting.build_unit(None, Path(temp), synthesis.TASK, self.evidence, {}, "", {}, section_title="测试")

    def test_invalid_calculation_withholds_its_cell_and_preserves_other_cells(self):
        other = fixtures.IDS[1]
        self.evidence[other].update(quote="2024年出口 20 MWh", value_literal="20", value="20", unit="MWh")
        self.evidence[self.eid]['unit'] = 'GWh'
        formula = {'operator': '-', 'operands': [{'evidence_id': self.eid}, {'evidence_id': other}]}
        row = {'cells': ['2024年', '100', '20', {'calculation': formula}], 'evidence_ids': [self.eid, other]}
        draft = {'blocks': [{'kind': 'table', 'headers': ['期间', '进口', '出口', '计算差值'], 'rows': [row]}]}
        result, notices = drafting.withhold_invalid(draft, self.evidence, synthesis.TASK, '贸易')
        self.assertEqual(result['blocks'][0]['rows'][0]['cells'], ['2024年', '100', '20', '—'])
        self.assertIn('列 3', notices[0])

    def test_calculated_cell_survives_candidate_validation(self):
        other = fixtures.IDS[1]
        self.evidence[self.eid]['unit'] = 'GWh'
        self.evidence[other].update(quote="2024年出口 20 GWh", value_literal="20", value="20", unit="GWh")
        formula = {'operator': '-', 'operands': [{'evidence_id': self.eid}, {'evidence_id': other}]}
        row = {'cells': ['2024年', '100', '20', {'calculation': formula}], 'evidence_ids': [self.eid, other]}
        draft = {'blocks': [{'kind': 'table', 'headers': ['期间', '进口', '出口', '计算差值'], 'rows': [row]}]}
        candidate, markdown, *_ = drafting.validate_draft(draft, self.evidence, synthesis.TASK, fixtures.BOOKS,
                                                           section_title='贸易')
        self.assertIn('80', markdown)
        self.assertEqual(candidate['units'][0]['calculations'], [formula])


if __name__ == "__main__":
    unittest.main()
