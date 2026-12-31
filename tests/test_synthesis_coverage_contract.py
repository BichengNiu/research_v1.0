from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app.stages.synthesis import draft as drafting
import test_synthesis_repair as fixtures
import test_synthesize as synthesis


class CoverageContractTests(unittest.TestCase):
    def setUp(self):
        self.evidence = deepcopy(fixtures.EVIDENCE)
        self.missing = fixtures.IDS[1]
        self.evidence[self.missing].update(relevance='direct', information_type='预测/估计数据')

    def test_empty_section_is_redrafted_once_then_disclosed(self):
        with TemporaryDirectory() as temp, patch.object(drafting, 'stored_draft', return_value={'blocks': []}) as stored:
            result = drafting.build_unit(None, Path(temp), synthesis.TASK, self.evidence, fixtures.BOOKS,
                                         '', {}, section_title='测试')
        self.assertEqual(stored.call_count, 2)
        self.assertEqual(result['candidate']['dispositions'][self.missing]['status'], 'omitted')
        self.assertTrue(any(self.evidence[self.missing]['summary'] in text
                            for text in result['candidate']['limitations']))

    def test_missing_direct_forecast_gets_one_repair_and_then_disclosure(self):
        draft = {'blocks': [fixtures.paragraph(fixtures.claim(0))]}
        with TemporaryDirectory() as temp, patch.object(drafting, 'stored_draft', return_value=draft), \
                patch.object(drafting.repair_mod, 'targeted_repair', return_value=draft) as repair:
            result = drafting.build_unit(None, Path(temp), synthesis.TASK, self.evidence, fixtures.BOOKS,
                                         '', {}, section_title='测试')
        self.assertEqual(repair.call_count, 1)
        self.assertEqual(result['candidate']['dispositions'][self.missing]['status'], 'omitted')


if __name__ == '__main__':
    unittest.main()
