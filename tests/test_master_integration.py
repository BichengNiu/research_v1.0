#!/usr/bin/env python3
"""Master contract probes against real project copies; no model calls or runtime router.
Run from any cwd: python tests/test_master_integration.py
"""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import importlib.util
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"skills/research-retrieve/scripts"))
from retrieve import plan as rplan, commit as rcommit, finish as rfinish
from common import seal, unseal
from word_fixture import word_fixture


ROOT = Path(__file__).resolve().parents[1]
R = ROOT / 'skills/research-retrieve/scripts/retrieve.py'
S = ROOT / 'skills/research-synthesize/scripts/synthesize.py'
NEW_R = 'retrieve-current'
NEW_S = 'synthesis-current'
QA = ROOT / 'tests/fixtures'
CATALOG = 'word-catalog'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')


def digest(path):
    return 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()


class MasterContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_tmp=tempfile.TemporaryDirectory()
        cls.fixture=Path(cls.fixture_tmp.name)/'project'
        project = ROOT / 'project'
        visuals = QA / 'word-visuals.json'
        shutil.copytree(project, cls.fixture, ignore=shutil.ignore_patterns('output', 'evidence', 'parsed', 'sources'))
        (cls.fixture / 'output').mkdir()
        source, raw = word_fixture()
        target = cls.fixture / source
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        # Never consume production output: initialize the test copy from explicit simulated annotations.
        p=rplan(cls.fixture,CATALOG,adapter_path=visuals);
        assert p['metrics']['parsed']==1 and p['metrics']['parse_reused']==0
        j=p['jobs'][0]
        bundle=read(QA/'word-annotations.json'); bundle['parse_checksum']=j['parse_checksum']
        rcommit(cls.fixture,CATALOG,j['key'],bundle); rfinish(cls.fixture,CATALOG)
        from selection import catalog, publish
        _, _, _, checksum = catalog(cls.fixture,CATALOG)
        publish(cls.fixture,NEW_R,CATALOG,'Word regression selection',read(QA/'word-decisions.json'),
                catalog_hash=checksum)
        cls.catalog_audit = read(cls.fixture/'output'/CATALOG/'audit.json')
        spec=importlib.util.spec_from_file_location('synthesize_fixture',S)
        synth=importlib.util.module_from_spec(spec); spec.loader.exec_module(synth)
        synth.prepare(cls.fixture,NEW_R,NEW_S,read(QA/'task.json'))
        for f in ('candidate.md','candidate.json'): shutil.copyfile(QA/f,cls.fixture/'output'/('.synthesize-'+NEW_S)/f)
        synth.finish(cls.fixture,NEW_S)
    @classmethod
    def tearDownClass(cls): cls.fixture_tmp.cleanup()
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / 'project'
        shutil.copytree(self.fixture, self.project)
        self.out = self.project / 'output'
        self.task = Path(self.tmp.name) / 'task.json'
        shutil.copyfile(QA / 'task.json', self.task)

    def invoke(self, script, args, code=0):
        p = subprocess.run([sys.executable, '-s', '-B', '-X', 'utf8', str(script), *map(str, args)],
                           capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return json.loads(p.stdout or p.stderr) if p.stdout or p.stderr.startswith('{') else p.stderr

    def retrieve(self, cmd, *args, code=0):
        return self.invoke(R, ['--project', self.project, cmd, *args], code)

    def plan(self, run='test-r', *args):
        return self.retrieve('plan', '--run', run, *args)

    def prepare(self, run='test-s', upstream=NEW_R, *args, code=0):
        return self.invoke(S, ['prepare', '--project', self.project, '--retrieve-run', upstream,
                              '--run', run, '--task', self.task, *args], code)

    def finish(self, run='test-s', code=0):
        return self.invoke(S, ['finish', '--project', self.project, '--run', run], code)

    def candidate(self, run='test-s'):
        for f in ('candidate.md', 'candidate.json'):
            shutil.copyfile(QA / f, self.out / ('.synthesize-' + run) / f)

    def test_01_current_contract_fixture_chain(self):
        # Test-only deterministic outputs, not actual new semantic work.
        a = read(self.out / NEW_R / 'audit.json')
        s = read(self.out / NEW_S / 'synthesis.json')
        self.assertEqual((a['status'], s['audit']['status']), ('provisional', 'provisional'))
        self.assertEqual(self.catalog_audit['metrics']['submitted'], 1)
        self.assertEqual((self.catalog_audit['chunks'], a['evidence_count'], s['audit']['disposition_count']), (83, 136, 136))
        self.assertEqual(s['input']['retrieve_run'], NEW_R)
        for file, field in [('plan.json','plan_hash'), ('audit.json','audit_hash'), ('evidence.jsonl','evidence_hash')]:
            self.assertEqual(digest(self.out / NEW_R / file), s['input'][field])
        for file, field in [('synthesis.md','markdown_hash'), ('synthesis.html','html_hash')]:
            self.assertEqual(digest(self.out / NEW_S / file), s['audit'][field])
        self.assertEqual(s['audit']['source_truth'], 'unverified')

    def test_02_current_inventory_reuses_valid_cache(self):
        p = self.plan()
        self.assertEqual([j['action'] for j in p['jobs']], ['reuse'])
        self.assertEqual(p['metrics']['files_hashed'], 1)
        a = self.retrieve('finish', '--run', 'test-r')
        self.assertEqual(a['status'], 'provisional')
        self.assertEqual(a['metrics']['files_hashed_at_finish'], 1)
        self.assertEqual(digest(self.out / 'test-r/evidence.jsonl'), digest(self.out / CATALOG / 'evidence.jsonl'))

    def test_03_strict_cannot_reuse_same_context(self):
        p = self.plan('strict-r', '--require-independent')
        self.assertEqual(p['required_review'], 'independent_context')
        self.assertEqual([j['action'] for j in p['jobs']], ['scan'])
        # Negative probe: deliberately try finalizing without new independent review.
        a = self.retrieve('finish', '--run', 'strict-r', code=2)
        self.assertEqual(a['status'], 'blocked')
        self.assertTrue(a['issues'])
        self.assertFalse((self.out / 'strict-r/audit.json').exists())
        result = self.prepare('strict-s', 'strict-r', code=2)
        self.assertIn('audit.json', result['error'])
        self.assertFalse((self.out / '.synthesize-strict-s').exists())

    def test_04_new_source_requires_scan(self):
        (self.project / 'sources/new.txt').write_text('新增测试资料。', encoding='utf-8')
        p = self.plan()
        self.assertEqual({j['source']:j['action'] for j in p['jobs']},
                         {'sources/分析框架.docx':'reuse', 'sources/new.txt':'scan'})

    def test_05_change_after_plan_requires_new_run(self):
        f = self.project / 'sources/new.txt'
        f.write_text('测试资料甲。', encoding='utf-8')
        self.plan()
        f.write_text('测试资料乙。', encoding='utf-8')
        # Validation failures use the shared structured blocked response.
        err = self.retrieve('finish', '--run', 'test-r', code=2)
        self.assertIn('live corpus changed since plan', err['error'])
        self.assertFalse((self.out / 'test-r/audit.json').exists())

    def test_06_retired_topic_switch_is_rejected(self):
        self.assertIn('--topic', self.retrieve('plan','--run','old','--topic','old',code=2))
        self.assertFalse((self.out/'.retrieve-old').exists())

    def test_07_synthesis_only_with_changed_objective(self):
        task = read(self.task)
        task['objective'] += '（测试：调整综合重点）'
        write(self.task, task)
        result = self.prepare()
        self.assertEqual(result['input']['retrieve_run'], NEW_R)
        self.assertEqual(result['task'], task)
        self.assertEqual(result['input']['evidence_hash'], digest(self.out / NEW_R / 'evidence.jsonl'))
        self.assertFalse((self.out / 'test-r').exists())

    def test_08_frozen_snapshot_does_not_prove_freshness(self):
        (self.project / 'sources/new.txt').write_text('测试新增资料。', encoding='utf-8')
        result = self.prepare()
        self.assertEqual(result['input']['evidence_count'], 136)
        self.assertEqual(result['input']['retrieve_run'], NEW_R)
        p = self.plan()
        self.assertEqual(len(p['inventory']), 2)
        # Master must choose plan for current requests; prepare intentionally accepts snapshots.

    def test_09_input_mutation_after_prepare_rejected(self):
        self.prepare()
        self.candidate()
        f = self.out / NEW_R / 'audit.json'
        f.write_bytes(f.read_bytes() + b'\n')
        result = self.finish(code=2)
        self.assertIn('upstream changed since prepare', result['error'])
        self.assertFalse((self.out / 'test-s').exists())
        self.assertTrue((self.out / '.synthesize-test-s/request.json').exists())

    def test_10_unsupported_version_rejected(self):
        f = self.out / NEW_R / 'audit.json'
        a = unseal(read(f))
        a['skill_version'] = 'invalid-version'
        write(f, seal(a))
        result = self.prepare(code=2)
        self.assertIn('unsupported Retrieve version', result['error'])

    def test_11_resume_without_overwriting(self):
        self.prepare()
        self.prepare(code=2)
        self.candidate()
        result = self.finish()
        self.assertEqual(result['status'], 'provisional')
        before = digest(self.out / 'test-s/synthesis.json')
        self.prepare(code=2)
        self.assertEqual(digest(self.out / 'test-s/synthesis.json'), before)
        self.assertFalse((self.out / '.synthesize-test-s').exists())

    def reuse(self, run=NEW_S, upstream=NEW_R, *args, code=0):
        return self.invoke(S, ['reuse', '--project', self.project, '--retrieve-run', upstream,
                               '--run', run, '--task', self.task, *args], code)

    def test_12_existing_output_hash_detects_corruption(self):
        d = self.out / NEW_S
        self.assertEqual(self.reuse()['run'], NEW_S)
        f = d / 'synthesis.md'
        f.write_bytes(f.read_bytes() + b'\n')
        result = self.reuse(code=2)
        self.assertIn('published output hash mismatch', result['error'])

    def test_13_subset_project_only_authorized_source(self):
        (self.project / 'sources/unrequested.txt').write_text('不在用户授权范围。', encoding='utf-8')
        original = self.project
        subset = original.parent / 'subset'
        (subset / 'sources').mkdir(parents=True)
        (subset / 'library').mkdir()
        shutil.copy2(original / 'sources/分析框架.docx', subset / 'sources/分析框架.docx')
        self.project = subset
        p = self.plan()
        self.assertEqual([i['source'] for i in p['inventory']], ['sources/分析框架.docx'])
        self.assertTrue((original / 'sources/unrequested.txt').exists())
        self.assertFalse((original / 'output/test-r').exists())

    def test_final_audit_rejects_unit_bearing_numeric_disposition(self):
        import validate
        job, = self.plan()['jobs']
        doc = read(self.project/'library/parsed'/(job['parse_key']+'.json'))['payload']
        bundle = read(QA/'word-annotations.json')
        # Submit derives host-owned fields (header/heading anchors, numeric bounds) before validation.
        chunks = {c['chunk_id']: c for c in doc['chunks']}
        bundle['evidence'] = [validate.host_context(e, chunks[e['chunk_id']], doc['chunks']) for e in bundle['evidence']]
        audit = validate.validate(doc, bundle, parsed_checksum=bundle['parse_checksum'])
        self.assertNotEqual(audit['status'], 'blocked', audit['issues'])
        # Move one unit-bearing atom back to a "context only" disposition, as a model might.
        atom = next(e for e in bundle['evidence'] if e['value'] and validate.unit_bearing(e['value_literal'])
                    and sum(x['chunk_id'] == e['chunk_id'] for x in bundle['evidence']) > 1)
        bundle['evidence'].remove(atom)
        review = next(r for r in bundle['reviews'] if r['chunk_id'] == atom['chunk_id'])
        for ids in (review['first_pass']['candidates'], review['second_pass']['candidates'], review['final_ids']):
            ids.remove(atom['id'])
        start = atom['value_start']
        review['numeric_dispositions'].append(dict(start=start, end=start + len(atom['value_literal']),
            token=atom['value_literal'], decision='context_only', reason='Covered elsewhere.'))
        issues = validate.validate(doc, bundle, parsed_checksum=bundle['parse_checksum'])['issues']
        self.assertTrue(any(i.startswith('unit-bearing number must be extracted as evidence, not context_only') for i in issues), issues)

    def test_14_early_finish_can_resume(self):
        (self.project / 'sources/new.txt').write_text('与主题无关的天气。', encoding='utf-8')
        p = self.plan()
        job = next(j for j in p['jobs'] if j['action']=='scan')
        a = self.retrieve('finish', '--run', 'test-r', code=2)
        self.assertEqual(a['status'], 'blocked')
        self.assertEqual({f.name for f in (self.out/'.retrieve-test-r').iterdir()}, {'plan.json'})
        doc = read(self.project/'library/parsed'/(job['parse_key']+'.json'))['payload']
        # Synthetic unrelated text fixture; not an independent semantic review.
        bundle = dict(atom_version='atom-1', parse_checksum=job['parse_checksum'],
                      retrieval_version=p['retrieval_version'], review_method='same_context',
                      review_provenance={'origin':'合成测试夹具；非独立复查'}, evidence=[], reviews=[])
        for ch in doc['chunks']:
            decision=dict(decision='exclude',candidates=[],reason='夹具：仅天气，无主题信息')
            bundle['reviews'].append(dict(chunk_id=ch['chunk_id'],first_pass=decision,second_pass=decision,
                                         final_ids=[],numeric_dispositions=[],unresolved=[]))
        result = self.task.parent/'bundle.json'; write(result,bundle)
        self.retrieve('submit','--run','test-r','--key',job['key'],'--result',result)
        a = self.retrieve('finish','--run','test-r')
        self.assertEqual(a['status'],'provisional')
        self.assertEqual(a['evidence_count'],308)
        self.assertTrue((self.out/'test-r/audit.json').exists())

    def test_15_explicit_partial_finalizes_blocked(self):
        (self.project/'sources/new.txt').write_text('未完成的资料。',encoding='utf-8')
        self.plan()
        a=self.retrieve('finish','--run','test-r','--allow-partial',code=2)
        self.assertEqual(a['status'],'blocked')
        self.assertTrue((self.out/'test-r/audit.json').exists())
        self.assertIn('already finalized', self.retrieve('finish','--run','test-r',code=2)['error'])
        self.assertIn('selection', self.prepare('partial-s','test-r',code=2)['error'])

    def mutate_taxonomy(self, version):
        path=next((self.project/'library/atoms').glob('*.json'))
        obj=read(path)
        obj['payload']['evidence'][0]['taxonomy_version']=version
        obj['checksum']='sha256:'+hashlib.sha256(json.dumps(obj['payload'],sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()).hexdigest()
        write(path,obj)
        return path,path.read_bytes()

    def test_16_invalid_taxonomy_is_quarantined(self):
        path,before=self.mutate_taxonomy('invalid-schema')
        p=self.plan()
        self.assertEqual(p['jobs'][0]['action'],'scan')
        self.assertFalse(path.exists())
        self.assertEqual(next((self.project/'library/quarantine').glob('*.json')).read_bytes(),before)
        self.assertEqual(self.retrieve('finish','--run','test-r',code=2)['status'],'blocked')
        self.assertFalse((self.out/'test-r/audit.json').exists())

    def test_17_missing_taxonomy_is_corruption(self):
        path,before=self.mutate_taxonomy(None)
        p=self.plan()
        self.assertEqual(p['jobs'][0]['action'],'scan')
        self.assertFalse(path.exists())
        self.assertEqual(next((self.project/'library/quarantine').glob('*.json')).read_bytes(),before)


    def test_19_reuse_rejects_changed_task_and_quality(self):
        task=read(self.task);task['objective']+='（新目标）';write(self.task,task)
        self.assertEqual(self.reuse(code=2)['reason'],'task_changed')




    def test_23_fixture_contains_only_expected_runs(self):
        self.assertEqual({f.name for f in self.out.iterdir()}, {CATALOG,NEW_R,NEW_S})
        self.assertTrue((self.out/NEW_S/'synthesis.html').is_file())


if __name__ == '__main__':
    unittest.main(verbosity=2)
