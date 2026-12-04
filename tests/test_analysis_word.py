"""Cold-start real Word parsing plus new same-context analysis cases; not a live model test."""
import json
import sys
import unittest
from pathlib import Path
import test_master_integration as master

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'skills/research-analyze/scripts'))
import analyze as a
import common


class WordAnalysisCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        master.MasterContracts.setUpClass()
        cls.addClassCleanup(master.MasterContracts.tearDownClass)
        cls.project = master.MasterContracts.fixture
        cls.cases = {c['key']:c for c in json.loads((ROOT/'tests/fixtures/analysis-word-cases.json').read_text(encoding='utf-8'))}

    def run_case(self, key):
        case = self.cases[key]
        run = 'word-analysis-'+key
        a.prepare(self.project, master.NEW_R, master.NEW_S, run, case['task'])
        _, research, evidence = a.context(self.project,run)
        self.assertEqual(len(evidence),136)
        research.update(revision=1, proposal=case['contract'], next_question=dict(question='是否限定冻结材料？',recommendation='是，不作外部事实确认'))
        a.write_research(self.project,run,research,0)
        research.update(revision=2,next_question=None,decisions=[dict(question='是否限定冻结材料？',answer='是，仅用于测试')])
        a.write_research(self.project,run,research,1)
        a.confirm(self.project,run,2)
        final, work = a.paths(self.project,run)
        common.write_json(work/'candidate.json',case['candidate'])
        self.assertEqual(a.finish(self.project,run)['status'],'provisional')
        self.assertEqual(a.verify(self.project,run)['status'],'provisional')
        result=common.unseal(common.read_json(final/'analysis.json'))
        self.assertEqual(result['audit']['disposition_count'],136)
        self.assertGreater(result['audit']['referenced_count'],0)
        self.assertEqual(result['audit']['source_truth'],'unverified')
        self.assertTrue((final/'analysis.html').is_file())
        self.assertTrue((final/'analysis.md').is_file())

    def test_growth(self): self.run_case('growth')
    def test_diversification(self): self.run_case('diversification')
    def test_market(self): self.run_case('market')
    def test_institutions(self): self.run_case('institutions')
    def test_risk(self): self.run_case('risk')
