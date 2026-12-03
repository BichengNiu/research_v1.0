#!/usr/bin/env python3
"""Reproducible integration/regression tests. No LLM, no network. All economic inputs are synthetic.
Usage: python -m unittest discover -s tests -v
"""
import copy
from contextlib import contextmanager
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'skills/research-retrieve/scripts'))
from retrieve import plan, commit, finish as retrieve_finish
from common import read_record, RETRIEVE_VERSION
from validate import evidence_id
spec = importlib.util.spec_from_file_location('synthesize', ROOT/'skills/research-synthesize/scripts/synthesize.py')
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)
TASK = {'objective':'综合示例石油经济预测和增长动力','language':'zh-CN','scope_confirmation':'已核对合成测试主题覆盖所需范围','methods':['thematic','mechanism']}


def validate(c,md,es,task):
    return s.validate_candidate(c,s.parse_document(md,zh=task['language'].lower().startswith('zh')),es,task)


def render(c,md,es,task,snap):
    return s.render_publication(c,s.parse_document(md,zh=task['language'].lower().startswith('zh')),es,task,snap)


def contract(subject):
    return {'subject':subject,'geography':'示例经济体','period':'2026','dimensions':['产出','增长动力'],'include':['直接相关'],'exclude':['无关背景'],'relation_policy':'source_explicit','context_policy':'necessary_only','dependency':'document_local'}


@contextmanager
def symlink_fixture(link, target, *, target_is_directory=False):
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as error:
        if getattr(error, 'winerror', None) != 1314:
            raise
        # Exercise the rejection branch when Windows denies symlink creation.
        is_symlink = Path.is_symlink
        with patch.object(Path, 'is_symlink', lambda path: path == link or is_symlink(path)):
            yield
    else:
        try:
            yield
        finally:
            link.unlink()


def project(root, empty=False):
    root.mkdir()
    (root/'sources').mkdir()
    (root/'library').mkdir()
    (root/'library/topics.json').write_text(json.dumps({'oil':{'aliases':[],'contract':contract('石油经济')},'oil2':{'aliases':[],'contract':contract('石油GDP及动力')}},ensure_ascii=False),encoding='utf-8')
    (root/'sources/a.txt').write_text('天气晴朗。\n' if empty else '机构A预计2026年石油GDP增长6.5%。\n机构A认为石油增产是增长动力。\n',encoding='utf-8')
    if not empty:
        (root/'sources/b.txt').write_text('机构B预计2026年石油GDP增长7.2%。\n机构B认为生产配额放宽促进产出增长。\n',encoding='utf-8')
    return root


def retrieval(root, run, topics, *, partial=False, empty=False):
    p=plan(str(root),run,topics)
    for i,j in enumerate(p['jobs']):
        if partial and i>0:
            continue
        if j['action']=='reuse':
            continue
        doc,checksum=read_record(root/'library/parsed'/(j['parse_key']+'.json'))
        es,rs=[],[]
        for ch in doc['chunks']:
            text=ch['text']; pred='预计' in text; cs=[]
            if not empty:
                value='6.5' if '6.5' in text else '7.2' if '7.2' in text else None
                e=dict(source=doc['source'],source_hash=doc['source_hash'],chunk_id=ch['chunk_id'],location=ch['location'],quote=text,quote_start=0,summary=text,topics=['石油经济'],geography='示例经济体',reference_period='2026' if pred else 'unknown',indicator='石油GDP增速' if pred else '增长动力',value=value,unit='%' if pred else None,value_literal=value+'%' if pred else None,value_start=text.index(value+'%') if pred else None,basis=None,qualifier=None,original_institution='机构A' if '机构A' in text else '机构B',publication_date=None,report_label=doc['source'],relevance='direct',relevance_reason='测试资料中直接相关',relation_anchors=[],status='unverified',information_type='预测/估计数据' if pred else '分析解释',information_subtype='预测数据' if pred else '原因解释',taxonomy_version='taxonomy-1',classification_reason='未来量化预测' if pred else '来源解释增长动力',attribute_tags=[])
                e['id']=evidence_id(j['topic_hash'],e); es.append(e); cs=[e['id']]
            decision='include' if cs else 'exclude'
            rs.append(dict(chunk_id=ch['chunk_id'],first_pass=dict(decision=decision,candidates=cs,reason='合成夹具既定判断'),second_pass=dict(decision=decision,candidates=cs,reason='合成夹具模拟判断'),final_ids=cs,numeric_dispositions=[],relevance_candidates=[],unresolved=[]))
        bundle=dict(topic_hash=j['topic_hash'],parse_checksum=checksum,retrieval_version=RETRIEVE_VERSION,review_method='same_context',review_provenance={'origin':'确定性合成测试模拟记录，非实际语义复查'},evidence=es,reviews=rs)
        commit(str(root),run,j['key'],bundle)
    return retrieve_finish(str(root),run,allow_partial=partial)


def candidate(es):
    # Group actual upstream records by predicted value vs explanation. The fixture is not an LLM benchmark.
    units=[]; ps=[]; dispositions={}; blocks=[]
    for i, pred in enumerate((True,False),1):
        group=[e for e in es.values() if ('预计' in e['quote'])==pred]
        if not group: continue
        pid=f'P{i:03}'
        by_quote={}
        for e in group: by_quote.setdefault(e['quote'],[]).append(e['id'])
        unit_ids=[]
        for quote,eids in by_quote.items():
            uid=f'S{len(units)+1:03}'
            units.append({'id':uid,'statement':quote,'evidence_ids':eids,'relation':'原句单项主张'})
            unit_ids.append(uid)
            for k,eid in enumerate(eids): dispositions[eid]={'status':'included' if k==0 else 'merged','important':True}
        body='；'.join(q.rstrip('。')+''.join(f'[{eid}]' for eid in eids) for q,eids in by_quote.items())+'。'
        ps.append({'id':pid,'unit_ids':unit_ids})
        blocks.append(f'<!-- {pid} -->\n{body}')
    return {'abstract': (blocks[0].split('\n',1)[1] if blocks else ''),'units':units,'dispositions':dispositions,'paragraphs':ps,'review':{'method':'same_context','origin':'合成测试夹具对照，非独立模型复查','coverage_note':'检查全部测试记录的处置及映射','fidelity_note':'按测试原句组织，未改变预测性质','unresolved':[]},'limitations':['合成测试数据，非真实经济数据。'],'notes':[],'references':[{'author':a,'date':None,'title':None,'description':'合成测试原件 '+a,'provenance':'合成测试原件','evidence_ids':[e['id'] for e in es.values() if e['original_institution']==a]} for a in sorted({e['original_institution'] for e in es.values()})]}, '# 测试材料\n\n'+'\n\n'.join(blocks)+'\n'


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(); base=Path(cls.tmp.name)
        cls.root=project(base/'normal')
        cls.a= retrieval(cls.root,'R',['oil'])
        cls.multi=retrieval(cls.root,'M',['oil','oil2'])
        cls.partial=project(base/'partial'); cls.pa=retrieval(cls.partial,'R',['oil'],partial=True)
        cls.empty=project(base/'empty',empty=True); cls.ea=retrieval(cls.empty,'R',['oil'],empty=True)
        cls.snap,cls.es=s.upstream(cls.root,'R'); cls.c,cls.md=candidate(cls.es)
        cls.counter=0

    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()

    def newrun(self, root=None, retrieve='R', task=None, partial=False):
        root=root or self.root
        Tests.counter+=1; run=f'S{Tests.counter:03}'
        s.prepare(root,retrieve,run,task or TASK,partial)
        _,work=s.run_paths(root,run,'synthesize')
        _,es=s.upstream(root,retrieve)
        c,md=candidate(es)
        self.write(work,c,md)
        return run,work,c,md

    def write(self,work,c,md):
        s.write_json(work/'candidate.json',c,overwrite=True); (work/'candidate.md').write_text(md,encoding='utf-8')

    def invalid(self,mutate):
        c,md=copy.deepcopy(self.c),self.md
        c,md=mutate(c,md)
        with self.assertRaises(ValueError): validate(c,md,self.es,TASK)

    def test_strict_json_both_readers(self):
        from common import decode
        for data in (b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":Infinity}', b'{"x":1e999}'):
            for reader in (decode,s.decode):
                with self.assertRaises(ValueError): reader(data)

    def test_corrupted_export_classification_rejected(self):
        f=self.root/'output/R/evidence.jsonl'; before=f.read_bytes()
        try:
            rows=before.splitlines(); e=s.decode(rows[0]); e['information_subtype']='INVALID'
            rows[0]=s.canonical(e); f.write_bytes(b'\n'.join(rows)+b'\n')
            with self.assertRaisesRegex(ValueError,'published file hash mismatch'): s.upstream(self.root,'R')
        finally: f.write_bytes(before)

    def test_reuse_missing_disposition_rejected(self):
        run,_,_,_=self.newrun(); s.finish(self.root,run)
        path=self.root/'output'/run/'synthesis.json'
        obj=s.decode(path.read_bytes()); obj['dispositions'].pop(next(iter(obj['dispositions'])))
        s.write_json(path,obj,overwrite=True)
        with self.assertRaisesRegex(ValueError,'publication checksum mismatch'): s.reuse(self.root,'R',run,TASK)

    def test_independent_requires_distinct_ids(self):
        review=copy.deepcopy(self.c['review']); review['method']='independent_context'
        with self.assertRaisesRegex(ValueError,'distinct context'): s.validate_review(review)
        review.update(first_context='A',second_context='A')
        with self.assertRaisesRegex(ValueError,'distinct context'): s.validate_review(review)
        review['second_context']='B'; s.validate_review(review)

    def test_scan_and_cache_equivalent_inputs(self):
        run='equivalent-retrieve'; p=plan(self.root,run,['oil'])
        self.assertTrue(all(j['action']=='reuse' for j in p['jobs']))
        retrieve_finish(self.root,run)
        snap,_=s.upstream(self.root,run)
        self.assertNotEqual(snap['plan_hash'],self.snap['plan_hash'])
        self.assertEqual(snap['input_identity'],self.snap['input_identity'])
        sr,_,_,_=self.newrun(); s.finish(self.root,sr)
        self.assertEqual(s.reuse(self.root,run,sr,TASK)['retrieve_run'],'R')

    def test_failed_publication_write_can_resume(self):
        from unittest.mock import patch
        import retrieve as r
        run='io-failure'; plan(self.root,run,['oil'])
        real=r.atomic
        def fail(path,data):
            if path.name=='report.html': raise OSError('simulated disk failure')
            return real(path,data)
        with patch('retrieve.atomic',side_effect=fail):
            with self.assertRaises(OSError): retrieve_finish(self.root,run)
        self.assertFalse((self.root/'output'/run).exists())
        self.assertEqual({p.name for p in (self.root/'output'/('.retrieve-'+run)).iterdir()},{'plan.json'})
        self.assertEqual(retrieve_finish(self.root,run)['status'],'provisional')
        self.assertEqual(r.verify_run(self.root,run)['status'],'provisional')

    def test_verify_run_corrupt_report(self):
        from retrieve import verify_run
        f=self.root/'output/R/report.html'; before=f.read_bytes()
        try:
            f.write_bytes(before+b'\n')
            with self.assertRaisesRegex(ValueError,'published file hash mismatch'): verify_run(self.root,'R')
        finally: f.write_bytes(before)

    def test_web_import_rejects_symlink_root_and_subdirectory(self):
        from ingest import import_web
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / 'outside'
            outside.mkdir()
            sources = root / 'sources'
            store = root / 'library/web'

            def fetcher(url):
                return b'<p>text</p>', url, {}

            with symlink_fixture(sources, outside, target_is_directory=True):
                with self.assertRaisesRegex(ValueError, 'symlink'):
                    import_web('https://example.com/a', sources, store, fetcher=fetcher)
            sources.mkdir()
            with symlink_fixture(sources / 'web', outside, target_is_directory=True):
                with self.assertRaisesRegex(ValueError, 'symlink'):
                    import_web('https://example.com/a', sources, store, fetcher=fetcher)
            self.assertFalse(list(outside.iterdir()))

    def test_invalid_host_refresh_invalidates_success(self):
        from ingest import import_web, SCHEMA
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); sources=root/'sources'; store=root/'library/web'; url='https://example.com/a'
            capture=root/'capture.json'
            s.write_json(capture,dict(schema=SCHEMA,url=url,title='Example',publisher='Example',publication_date=None,language='en',canonical_hint=None,capture_kind='host_rendered',status='parsed',issues=[],assets=[],units=[{'kind':'paragraph','text':'A complete sample paragraph.'}]))
            self.assertEqual(import_web(url,sources,store,host=capture)['status'],'parsed')
            capture.write_text('invalid',encoding='utf-8')
            result=import_web(url,sources,store,refresh=True,host=capture)
            self.assertEqual(result['status'],'failed')
            self.assertEqual(s.decode((sources/result['path']).read_bytes())['status'],'failed')
            def fail(url): raise OSError('synthetic failure')
            self.assertNotEqual(import_web(url,sources,store,fetcher=fail)['action'],'reuse_snapshot')

    def test_removed_review_mode_rejected(self):
        from common import read_record
        from validate import validate
        p=plan(self.root,'review-mode',['oil']); j=p['jobs'][0]
        doc,checksum=read_record(self.root/'library/parsed'/(j['parse_key']+'.json'))
        bundle,_=read_record(self.root/'library/evidence'/(j['key']+'.json'))
        bundle['review_method']='replay'
        self.assertEqual(validate(doc,j['topic_hash'],bundle,parsed_checksum=checksum)['status'],'blocked')

    def test_numeric_token_boundaries_and_fullwidth(self):
        from validate import check_numeric
        for text,literal,value,unit,expected in [('增长6.5％','6.5％','6.5','%',True),('分别收缩6.3%和6.4%','6.4%','-6.4','%',True),('分别增长6.3%和6.4%','6.4%','-6.4','%',False),('增长16.5%','6.5%','6.5','%',False),('增长6.5%','6','6','%',False),('产量190万桶','190','190','万桶',False)]:
            problems=[]; e=dict(value_literal=literal,value=value,unit=unit,value_start=text.index(literal),qualifier=None,relation_anchors=[])
            check_numeric(e,text,0,len(text),problems.append)
            self.assertEqual(not problems,expected,(text,literal,problems))

    def test_failed_web_refresh_cannot_reuse_previous_capture(self):
        from ingest import import_web, SCHEMA
        from common import read_json
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); sources=root/'sources'; store=root/'library'/'web'
            url='https://example.com/article'
            capture=root/'capture.json'
            s.write_json(capture,dict(schema=SCHEMA,url=url,title='Example',publisher='Example',publication_date=None,language='en',canonical_hint=None,capture_kind='host_rendered',status='parsed',issues=[],assets=[],units=[{'kind':'paragraph','text':'A complete sample paragraph.'}]))
            first=import_web(url,sources,store,host=capture)
            self.assertEqual(first['status'],'parsed')
            def fail(url): raise OSError('synthetic fetch failure')
            second=import_web(url,sources,store,refresh=True,fetcher=fail)
            self.assertEqual(second['status'],'failed')
            self.assertNotEqual(first['source_hash'],second['source_hash'])
            current=read_json(sources/second['path'])
            self.assertEqual(current['status'],'failed')
            self.assertEqual(current['units'],[])
            self.assertFalse((store/'history').exists())
            self.assertEqual(read_json(store/'registry.json')[url]['status'],'failed')


    def test_actual_retrieve_handoff(self):
        self.assertEqual(self.a['status'],'provisional'); self.assertEqual(len(self.es),4)
        run,work,_,_=self.newrun(); result=s.finish(self.root,run)
        final=self.root/'output'/run
        self.assertEqual(result['status'],'provisional'); self.assertEqual(result['disposition_coverage'],1)
        self.assertEqual(result['important_inclusion_rate'],1); self.assertFalse(work.exists())
        self.assertEqual({p.name for p in final.iterdir()},{'synthesis.md','synthesis.json','synthesis.html'})
        data=json.loads((final/'synthesis.json').read_text()); self.assertEqual(data['audit']['markdown_hash'],s.digest((final/'synthesis.md').read_bytes()))
        self.assertIn('未进行独立复查',(final/'synthesis.md').read_text())
        with self.assertRaises(ValueError): s.finish(self.root,run)
        self.assertEqual(s.upstream(self.root,'R')[0],self.snap)

    def test_retrieve_failed_report_does_not_publish(self):
        from unittest.mock import patch
        run='render-failure'
        plan(str(self.root),run,['oil'])
        def blocked_render(*args,output_dir,**kwargs):
            folder=output_dir/'attachments';folder.mkdir()
            (folder/'test.txt').write_text('staged',encoding='utf-8')
            return '<html>blocked</html>',{'report_status':'blocked','issues':['synthetic render failure']}
        with patch('report.render',side_effect=blocked_render):
            result=retrieve_finish(str(self.root),run)
        self.assertEqual(result['status'],'blocked')
        self.assertEqual({f.name for f in (self.root/'output'/('.retrieve-'+run)).iterdir()},{'plan.json'})
        self.assertFalse((self.root/'output'/run).exists())
        self.assertEqual(retrieve_finish(str(self.root),run)['status'],'provisional')

    def test_reuse_rejects_unresolved_review(self):
        run,_,_,_=self.newrun();s.finish(self.root,run)
        path=self.root/'output'/run/'synthesis.json'
        data=json.loads(path.read_text());data['review']['unresolved']=['synthetic unresolved']
        obj=s.unseal(json.loads(path.read_text())); obj['review']=data['review']; s.write_json(path,s.sealed(obj),overwrite=True)
        with self.assertRaisesRegex(ValueError,'unresolved semantic review'):
            s.reuse(self.root,'R',run,TASK)

    def test_actual_multi_topic(self):
        run,_,_,_=self.newrun(retrieve='M'); result=s.finish(self.root,run)
        self.assertEqual(result['evidence_count'],8); self.assertEqual(result['disposition_coverage'],1)

    def test_actual_blocked_default_and_authorized_partial(self):
        self.assertEqual(self.pa['status'],'blocked')
        with self.assertRaisesRegex(ValueError,'upstream blocked'): s.prepare(self.partial,'R','DENIED',TASK)
        self.assertFalse((self.partial/'output/.synthesize-DENIED').exists())
        run,_,_,_=self.newrun(root=self.partial,partial=True); result=s.finish(self.partial,run)
        self.assertEqual(result['status'],'blocked'); self.assertEqual(result['structural_status'],'passed')
        self.assertIn('仅为部分材料',(self.partial/'output'/run/'synthesis.md').read_text())

    def test_actual_empty(self):
        run,_,_,_=self.newrun(root=self.empty); result=s.finish(self.empty,run)
        self.assertIsNone(result['disposition_coverage']); self.assertIsNone(result['important_inclusion_rate'])
        self.assertIn('未纳入有效证据',(self.empty/'output'/run/'synthesis.md').read_text())

    def test_missing_disposition(self):
        def m(c,md): c['dispositions'].pop(next(iter(c['dispositions']))); return c,md
        self.invalid(m)

    def test_unknown_citation(self):
        self.invalid(lambda c,md:(c,md+'[E'+'0'*24+']'))

    def test_missing_citation(self):
        self.invalid(lambda c,md:(c,md.replace('['+next(iter(self.es))+']','',1)))

    def test_malformed_citation(self):
        self.invalid(lambda c,md:(c,md+'[E123]'))

    def test_unmapped_paragraph(self):
        self.invalid(lambda c,md:(c,md+'\n\n未映射主张。\n'))

    def test_unused_unit(self):
        def m(c,md):
            c['units'].append({'id':'S999','statement':'测试','relation':'测试','evidence_ids':[next(iter(self.es))]})
            return c,md
        self.invalid(m)

    def test_inconsistent_disposition(self):
        def m(c,md): c['dispositions'][next(iter(self.es))]={'status':'omitted','important':True,'reason':'测试'}; return c,md
        self.invalid(m)

    def test_duplicate_paragraph(self):
        def m(c,md): c['paragraphs'].append(copy.deepcopy(c['paragraphs'][0])); return c,md
        self.invalid(m)

    def test_unresolved_review(self):
        def m(c,md): c['review']['unresolved']=['预测误写为实际数据']; return c,md
        self.invalid(m)

    def test_removed_length_config(self):
        task={**TASK,'length':{'metric':'han_characters','min':10000,'max':10000}}
        with self.assertRaisesRegex(ValueError,"unknown .*length"): s.task_config(task)

    def test_length_is_diagnostic_only(self):
        run,work,c,md=self.newrun()
        baseline=validate(c,md,self.es,TASK)['body_length']['count']
        # Structural test only: long candidate should not be rejected by length.
        md=md.replace('<!-- P001 -->\n','<!-- P001 -->\n'+'测试正文'*5000,1)
        self.write(work,c,md)
        result=s.finish(self.root,run)
        self.assertEqual(result['body_length']['count'],baseline+20000)
        self.assertEqual(result['structural_status'],'passed')

    def test_important_omission_disclosed(self):
        run,work,c,md=self.newrun()
        removed=set(c['paragraphs'].pop()['unit_ids']); omitted_ids=[eid for u in c['units'] if u['id'] in removed for eid in u['evidence_ids']]; c['units']=[u for u in c['units'] if u['id'] not in removed]
        for eid in omitted_ids: c['dispositions'][eid]={'status':'omitted','important':True,'reason':'合成测试：模拟用户明确要求仅保留预测段落'}
        md=md.split('<!-- P002 -->')[0];
        for ref in c['references']: ref['evidence_ids']=[e for e in ref['evidence_ids'] if e not in omitted_ids]
        self.write(work,c,md)
        result=s.finish(self.root,run); self.assertEqual(result['important_inclusion_rate'],.5)
        self.assertIn('未纳入重要证据',(self.root/'output'/run/'synthesis.md').read_text())

    def test_changed_upstream_after_prepare(self):
        run,work,_,_=self.newrun(); path=self.root/'output/R/audit.json'; before=path.read_bytes()
        try:
            path.write_bytes(before+b'\n')
            with self.assertRaisesRegex(ValueError,'upstream changed'): s.finish(self.root,run)
            self.assertTrue(work.exists()); self.assertFalse((self.root/'output'/run).exists())
        finally: path.write_bytes(before)

    def test_bad_version_and_count(self):
        path=self.root/'output/R/audit.json'; before=path.read_bytes()
        try:
            data=s.unseal(json.loads(before)); data['skill_version']='invalid-version'; s.write_json(path,s.sealed(data),overwrite=True)
            with self.assertRaisesRegex(ValueError,'unsupported Retrieve version'): s.upstream(self.root,'R')
            data=s.unseal(json.loads(before)); data['evidence_count']=9; s.write_json(path,s.sealed(data),overwrite=True)
            with self.assertRaisesRegex(ValueError,'evidence count mismatch'): s.upstream(self.root,'R')
        finally: path.write_bytes(before)

    def test_duplicate_evidence_id(self):
        path=self.root/'output/R/evidence.jsonl'; before=path.read_bytes()
        try:
            path.write_bytes(before+before.splitlines()[0]+b'\n')
            with self.assertRaisesRegex(ValueError,'published file hash mismatch'): s.upstream(self.root,'R')
        finally: path.write_bytes(before)

    def test_plan_checksum(self):
        path=self.root/'output/R/plan.json'; before=path.read_bytes()
        try:
            data=json.loads(before); data['payload']['skill_version']='invalid-version'; s.write_json(path,data,overwrite=True)
            with self.assertRaisesRegex(ValueError,'(?:checksum|file hash) mismatch'): s.upstream(self.root,'R')
        finally: path.write_bytes(before)

    def test_report_failure_does_not_raise_status(self):
        # Explicit mutation is a synthetic negative contract test, not a real report failure.
        path=self.root/'output/R/audit.json'; before=path.read_bytes()
        try:
            data=s.unseal(json.loads(before)); data['report']['report_status']='blocked'; data['report']['issues']=['模拟报告验收失败']; data['status']='blocked'; s.write_json(path,s.sealed(data),overwrite=True)
            with self.assertRaisesRegex(ValueError,'upstream blocked'): s.prepare(self.root,'R','RFAIL',TASK)
            run,_,_,_=self.newrun(partial=True); r=s.finish(self.root,run)
            self.assertEqual(r['status'],'blocked'); self.assertIn('模拟报告验收失败',(self.root/'output'/run/'synthesis.md').read_text())
        finally: path.write_bytes(before)

    def test_invalid_run_and_no_overwrite(self):
        with self.assertRaises(ValueError): s.prepare(self.root,'R','../bad',TASK)
        with self.assertRaises(ValueError): s.prepare(self.root,'R','R',TASK)
        run,_,_,_=self.newrun()
        with self.assertRaises(ValueError): s.prepare(self.root,'R',run,TASK)

    def test_task_invalid_method(self):
        with self.assertRaises(ValueError): s.task_config({**TASK,'methods':['unknown']})

    def test_removed_style_config_and_counts(self):
        task={**TASK,'style':'政策简报；简明扼要'}
        with self.assertRaisesRegex(ValueError,"unknown .*style"): s.task_config(task)
        self.assertEqual(s.count_length('增长2%[E'+'0'*24+']','han_characters'),2)
        self.assertEqual(s.count_length('Oil GDP increased year-on-year.','words'),4)

    def test_bibliography_complete(self):
        self.invalid(lambda c,md:(dict(c,references=c['references'][:-1]),md))
    def test_bibliography_no_duplicate_evidence(self):
        def m(c,md): c['references'][1]['evidence_ids'].append(c['references'][0]['evidence_ids'][0]); return c,md
        self.invalid(m)
    def test_bibliography_no_unsafe_url(self):
        def m(c,md): c['references'][0]['url']='javascript:alert(1)'; return c,md
        self.invalid(m)
    def test_note_missing(self):
        self.invalid(lambda c,md:(c,md+'[!N001]'))
    def test_note_duplicate(self):
        self.invalid(lambda c,md:(dict(c,notes=[{'id':'N001','text':'测试附注'}]),md+'[!N001][!N001]'))
    def test_note_orphan(self):
        self.invalid(lambda c,md:(dict(c,notes=[{'id':'N001','text':'测试附注'}]),md))
    def test_note_not_counted(self):
        self.assertEqual(s.count_length('增长[!N001]','han_characters'),2)
    def test_publication_links_and_hash(self):
        from html.parser import HTMLParser
        class Links(HTMLParser):
            def __init__(self): super().__init__(); self.ids=[]; self.targets=[]
            def handle_starttag(self,tag,attrs):
                a=dict(attrs)
                if 'id' in a:self.ids.append(a['id'])
                if a.get('href','').startswith('#'):self.targets.append(a['href'][1:])
        run,work,c,md=self.newrun(); c['notes']=[{'id':'N001','text':'示例口径说明'}]; md=md.rstrip()+'[!N001]\n';self.write(work,c,md);s.finish(self.root,run)
        path=self.root/'output'/run; h=(path/'synthesis.html').read_text(); l=Links(); l.feed(h)
        self.assertEqual(len(l.ids),len(set(l.ids)));self.assertTrue(set(l.targets)<=set(l.ids));self.assertNotIn('说明与局限',h)
        self.assertEqual(json.loads((path/'synthesis.json').read_text())['audit']['html_hash'],s.digest((path/'synthesis.html').read_bytes()))
    def test_metadata_year_and_apa_types(self):
        c,md=copy.deepcopy(self.c),self.md
        r=c['references'][0];r.update(date='2026',title='Synthetic paper',type='journal_article',container='Synthetic Journal',volume='8',issue='2',pages='10–21',short_author='A',url='https://example.invalid/paper')
        validate(c,md,self.es,TASK);m,h,p=render(c,md,self.es,TASK,self.snap)
        self.assertIn('（A, 2026）',h);self.assertIn('<i>Synthetic Journal</i>, <i>8</i>(2), 10–21.',h)
    def test_reference_year_conflict(self):
        c,md=copy.deepcopy(self.c),self.md; e=copy.deepcopy(self.es); eid=c['references'][0]['evidence_ids'][0];e[eid]['publication_date']='2026-10';c['references'][0]['date']='2025'
        with self.assertRaisesRegex(ValueError,'date conflicts'):validate(c,md,e,TASK)
    def test_same_author_same_year_suffix(self):
        c,md=copy.deepcopy(self.c),self.md
        for i,r in enumerate(c['references']):r.update(author='Test Institute',date='2026',title=['Alpha','Beta'][i])
        validate(c,md,self.es,TASK);_,h,p=render(c,md,self.es,TASK,self.snap)
        self.assertEqual({r['citation_year'] for r in p['references']},{'2026a','2026b'})
    def test_multi_source_superscript(self):
        c,md=copy.deepcopy(self.c),self.md
        p=c['paragraphs'][0]; selected=[u for u in c['units'] if u['id'] in p['unit_ids']]
        eids=[eid for u in selected for eid in u['evidence_ids']]
        p['unit_ids']=[selected[0]['id']]; selected[0]['evidence_ids']=eids
        c['units'].remove(selected[1]); c['dispositions'][eids[1]]['status']='merged'
        md=self.replace_first_block(md,lambda b:'共同预测增长'+''.join('['+e+']' for e in eids)+'。')
        with self.assertRaisesRegex(ValueError,'distinct quantitative claims'): validate(c,md,self.es,TASK)
        es=copy.deepcopy(self.es); es[eids[1]]['value']=es[eids[0]]['value']
        validate(c,md,es,TASK);_,h,publication=render(c,md,es,TASK,self.snap)
        self.assertIn('等）<sup>[',h);self.assertEqual(len(publication['citation_groups'][0]['reference_numbers']),2)

    def test_chinese_first_line_indent(self):
        md=self.md.replace('<!-- P001 -->\n','<!-- P001 -->\n\u3000\u3000')
        validate(self.c,md,self.es,TASK)
        m,h,_=render(self.c,md,self.es,TASK,self.snap)
        self.assertIn('html:lang(zh) p.body-paragraph{text-indent:2em}',h)
        self.assertEqual(h.count('<p class="body-paragraph">'),len(self.c['paragraphs']))
        self.assertEqual(sum(x.startswith('\u3000\u3000') for x in m.splitlines()),len(self.c['paragraphs'])+1)
        self.assertNotIn('\u3000\u3000\u3000',m)
        self.assertNotIn('<p class="body-paragraph">\u3000',h)
        self.assertNotIn('class="body-paragraph" id="note-',h)
        self.assertIn('class="reference"',h)
        self.assertEqual(s.count_length('\n'.join(line for b in s.parse_document(md)['blocks'].values() for line in s.block_lines(b)),'han_characters'),s.count_length('\n'.join(line for b in s.parse_document(self.md)['blocks'].values() for line in s.block_lines(b)),'han_characters'))

    def test_indent_excludes_tables_lists_and_english(self):
        from copy import deepcopy
        c=deepcopy(self.c)
        blocks=['\n'.join(s.block_lines(b)) for b in s.parse_document(self.md)['blocks'].values()]
        first,second=blocks
        m,h,_=render(c,'# 示例\n\n<!-- P001 -->\n| 指标 | 值 |\n| --- | --- |\n| 增速 | '+first+' |\n\n<!-- P002 -->\n- '+second,c and self.es,TASK,self.snap)
        self.assertIn('<table>',h);self.assertIn('<ul>',h)
        self.assertEqual(m.count('\u3000\u3000'),1);self.assertNotIn('<p class="body-paragraph">',h)
        m,h,_=render(c,self.md,self.es,{**TASK,'language':'en'},self.snap)
        self.assertNotIn('\u3000\u3000',m)

    def test_three_heading_levels_and_reset(self):
        md = self.md.replace('<!-- P001 -->', '## 一、增长判断\n\n### （一）产出预测\n\n#### 1. 机构预测存在差异\n\n<!-- P001 -->').replace('<!-- P002 -->', '## 二、增长动力\n\n### （一）生产影响产出\n\n#### 1. 增产支撑增长\n\n<!-- P002 -->')
        stats = validate(self.c, md, self.es, TASK)
        self.assertEqual(stats['paragraph_count'], 2)
        m,h,_ = render(self.c,md,self.es,TASK,self.snap)
        self.assertIn('<h4>1. 机构预测存在差异</h4>',h)
        self.assertIn('#### 1. 增产支撑增长',m)
        self.assertEqual(h.count('class="body-paragraph"'),2)

    def test_fourth_body_level_rejected(self):
        self.invalid(lambda c,md:(c,md.replace('<!-- P001 -->','## 一、主标题\n### （一）二级\n#### 1. 三级\n##### 四级\n<!-- P001 -->')))

    def test_skipped_level_rejected(self):
        self.invalid(lambda c,md:(c,md.replace('<!-- P001 -->','### （一）跳级\n<!-- P001 -->')))

    def test_incorrect_numbering_rejected(self):
        self.invalid(lambda c,md:(c,md.replace('<!-- P001 -->','## 二、错误起始序号\n<!-- P001 -->')))

    def test_child_number_reset_required(self):
        self.invalid(lambda c,md:(c,md.replace('<!-- P001 -->','## 一、第一部分\n### （一）第一子项\n<!-- P001 -->').replace('<!-- P002 -->','## 二、第二部分\n### （二）错误子项\n<!-- P002 -->')))

    def test_chinese_numbering(self):
        for n, expected in [(1,'一'),(10,'十'),(11,'十一'),(20,'二十'),(101,'一百零一'),(110,'一百一十'),(1001,'一千零一')]:
            self.assertEqual(s.chinese_number(n),expected)

    def test_duplicate_json_keys(self):
        with self.assertRaisesRegex(ValueError,'duplicate JSON key'): s.decode('{"a":1,"a":2}')

    def test_abstract_required(self):
        self.invalid(lambda c,md:(dict(c,abstract=''),md))

    def test_abstract_unknown_evidence(self):
        self.invalid(lambda c,md:(dict(c,abstract='预测增长[E'+'0'*24+']。'),md))

    def test_abstract_malformed_evidence(self):
        self.invalid(lambda c,md:(dict(c,abstract=c['abstract']+'[E123]'),md))

    def test_abstract_uncited(self):
        self.invalid(lambda c,md:(dict(c,abstract='预测增长。'),md))

    def test_abstract_unsafe_markup_and_notes(self):
        for extra in ('<script>alert(1)</script>','[!N001]','[link](https://example.invalid)','\n第二段'):
            self.invalid(lambda c,md:(dict(c,abstract=c['abstract']+extra),md))

    def test_abstract_cannot_use_omitted_evidence(self):
        c=copy.deepcopy(self.c); md=self.md.split('<!-- P002 -->')[0]
        removed=set(c['paragraphs'].pop()['unit_ids']); omitted_ids=[eid for u in c['units'] if u['id'] in removed for eid in u['evidence_ids']]; c['units']=[u for u in c['units'] if u['id'] not in removed]
        for eid in omitted_ids:
            c['dispositions'][eid]={'status':'omitted','important':True,'reason':'test omission'}
        for ref in c['references']:
            ref['evidence_ids']=[e for e in ref['evidence_ids'] if e not in omitted_ids]
        c['abstract']+='驱动力['+omitted_ids[0]+']。'
        with self.assertRaisesRegex(ValueError,'abstract citations must refer to included'):
            validate(c,md,self.es,TASK)

    def test_abstract_not_counted_in_body_coverage(self):
        c=copy.deepcopy(self.c); old=validate(c,self.md,self.es,TASK)
        c['abstract']=c['abstract']*2; new=validate(c,self.md,self.es,TASK)
        self.assertEqual(old['body_length'],new['body_length'])
        self.assertEqual(old['important_inclusion_rate'],new['important_inclusion_rate'])
        self.assertEqual(new['abstract_length']['count'],2*old['abstract_length']['count'])

    def test_abstract_render_and_mapping(self):
        m,h,p=render(self.c,self.md,self.es,TASK,self.snap)
        self.assertLess(h.index('</h1>'),h.index('class="abstract"'))
        self.assertLess(h.index('class="abstract"'),h.index('class="body-paragraph"'))
        self.assertLess(m.index('**摘要**'),m.index('<!-- P001 -->'))
        abstract=h.split('<section class="abstract">',1)[1].split('</section>',1)[0]
        self.assertNotIn('<a ',abstract);self.assertNotIn('class="citation"',abstract)
        self.assertIn(s.CITE.sub('',self.c['abstract']),abstract)
        self.assertTrue(s.CITE.findall(self.c['abstract']))
        self.assertTrue(all(g['paragraph_id'] for g in p['citation_groups']))
        self.assertLess(h.index('class="abstract"'),h.index('class="logic-map"'))
        self.assertLess(h.index('class="logic-map"'),h.index('class="body-paragraph"'))
        self.assertLess(m.index('**摘要**'),m.index('## 逻辑架构图'))
        self.assertLess(m.index('## 逻辑架构图'),m.index('<!-- P001 -->'))
        self.assertNotIn('<a ',m.split('**摘要**',1)[1].split('---',1)[0])

    def test_empty_heading_rejected(self):
        self.invalid(lambda c,md:(c,md.replace('<!-- P001 -->','## 一、空章节\n## 二、有效章节\n<!-- P001 -->')))

    def test_unmapped_tail_heading_rejected(self):
        self.invalid(lambda c,md:(c,md+'\n## 一、空章节\n'))

    def test_leading_blanks_no_insertion_error(self):
        m,h,_=render(self.c,'\n\n'+self.md,self.es,TASK,self.snap)
        self.assertLess(m.index('**摘要**'),m.index('## 逻辑架构图'))
        self.assertLess(m.index('## 逻辑架构图'),m.index('<!-- P001 -->'))
        self.assertEqual(m.count('**摘要**'),1)

    def test_abstract_empty_body(self):
        _,es=s.upstream(self.empty,'R'); c,md=candidate(es)
        validate(c,md,es,TASK)
        _,h,p=render(c,md,es,TASK,s.upstream(self.empty,'R')[0])
        self.assertIn('无法形成实质性综合摘要',h);self.assertEqual(len(p['logic_tree']),1)
        c['abstract']='虚构数据。'
        with self.assertRaisesRegex(ValueError,'empty body requires empty abstract'): validate(c,md,es,TASK)

    def test_tree_exact_parentage_and_order(self):
        md=self.md.replace('<!-- P001 -->','## 一、A\n### （一）B\n#### 1. C\n<!-- P001 -->').replace('<!-- P002 -->','## 二、D\n### （一）E\n<!-- P002 -->')
        validate(self.c,md,self.es,TASK)
        m,h,p=render(self.c,md,self.es,TASK,self.snap)
        tree=p['logic_tree']
        self.assertEqual([n['parent'] for n in tree],[None,'heading-1','heading-2','heading-3','heading-1','heading-5'])
        self.assertEqual([n['title'] for n in tree],['测试材料','一、A','（一）B','1. C','二、D','（一）E'])
        from html.parser import HTMLParser
        class Links(HTMLParser):
            def __init__(self): super().__init__();self.ids=[];self.hrefs=[]
            def handle_starttag(self,tag,attrs):
                a=dict(attrs)
                if 'id' in a:self.ids.append(a['id'])
                if a.get('href','').startswith('#heading-'):self.hrefs.append(a['href'][1:])
        for text in (m,h):
            l=Links();l.feed(text);self.assertEqual(l.hrefs,[n['id'] for n in tree]);self.assertTrue(set(l.hrefs)<=set(l.ids))
        self.assertLess(h.index('class="logic-map"'),h.index('class="notes"'))
        self.assertLess(m.index('## 逻辑架构图'),m.index('## 附注'))

    def test_tree_no_heading_invention(self):
        _,h,p=render(self.c,self.md,self.es,TASK,self.snap)
        self.assertEqual(len(p['logic_tree']),1);self.assertIn('仅显示总标题',h)

    def test_document_title_required(self):
        self.invalid(lambda c,md:(c,md.replace('# 测试材料\n','')))


    def replace_first_block(self, md, fn):
        start = md.index('<!-- P001 -->\n') + len('<!-- P001 -->\n')
        end = md.index('\n', start)
        return md[:start] + fn(md[start:end]) + md[end:]

    def test_manual_abstract_citations_rejected(self):
        for citation in ('（ENBD, 2026）', '(Smith, 2026a)', '（机构, n.d.）', '[1, 2, 3]', '[55–67]'):
            with self.subTest(citation=citation):
                self.invalid(lambda c,md:(dict(c,abstract=c['abstract']+citation),md))

    def test_ragged_table_rejected(self):
        self.invalid(lambda c,md:(c,self.replace_first_block(md,lambda b:'| A | B |\n| --- | --- |\n| '+b+' | B | C |')))

    def test_uncited_table_row_rejected(self):
        self.invalid(lambda c,md:(c,self.replace_first_block(md,lambda b:'| A | B |\n| --- | --- |\n| A | '+b+' |\n| 未提供依据的指标 | 999% |')))

    def test_invalid_table_header_separator_rejected(self):
        for header in ('| A | B |\n| --- | BAD |', '| A | B |\n| --- | --- |\n没有管道'):
            self.invalid(lambda c,md:(c,self.replace_first_block(md,lambda b:header+'\n| A | '+b+' |')))

    def test_format_only_block_rejected(self):
        self.invalid(lambda c,md:(c,self.replace_first_block(md,lambda b:'**'+''.join('['+e+']' for e in s.CITE.findall(b))+'**')))

    def test_mixed_list_rejected_even_if_all_cited(self):
        self.invalid(lambda c,md:(c,self.replace_first_block(md,lambda b:'- '+b+'\n1. '+b)))

    def test_uncited_list_item_rejected(self):
        self.invalid(lambda c,md:(c,self.replace_first_block(md,lambda b:'- '+b+'\n- 未引用的事实')))

    def test_unsupported_table_and_list_not_reinterpreted_as_prose(self):
        for fn in (lambda b: 'A | B\n--- | ---\nA | '+b,
                   lambda b: '+ '+b+'\n+ 无证据项',
                   lambda b: '1) '+b+'\n2) 无证据项'):
            self.invalid(lambda c,md:(c,self.replace_first_block(md,fn)))

    def test_valid_table_and_ordered_list(self):
        md=self.replace_first_block(self.md,lambda b:'| 指标 | 数值 |\n| --- | --- |\n| 增长 | '+b+' |')
        md=md.replace('<!-- P002 -->\n','<!-- P002 -->\n1. ')
        stats=validate(self.c,md,self.es,TASK)
        m,h,p=render(self.c,md,self.es,TASK,self.snap)
        self.assertEqual(stats['paragraph_count'],2)
        self.assertIn('<table>',h);self.assertIn('<ol>',h)
        self.assertEqual(len(p['citation_groups']),len(list(s.GROUP.finditer(md))))
        self.assertIn('| 增长 |',m)

    def test_reverse_index_is_derived_and_unknown_field_rejected(self):
        self.invalid(lambda c,md:(dict(c,dispositions={**c['dispositions'],next(iter(self.es)):{**c['dispositions'][next(iter(self.es))],'unit_ids':['S001']}}),md))
        validate(self.c,self.md,self.es,TASK)

    def test_published_metadata_stored_once(self):
        run,work,c,md=self.newrun()
        c['notes']=[{'id':'N001','text':'测试口径'}]
        self.write(work,c,md.rstrip()+'[!N001]\n')
        s.finish(self.root,run)
        data=json.loads((self.root/'output'/run/'synthesis.json').read_text())
        self.assertNotIn('references',data);self.assertNotIn('notes',data)
        self.assertTrue(data['publication']['references'])
        self.assertEqual(sum(n['id']=='N001' for n in data['publication']['notes']),1)
        self.assertTrue(all('unit_ids' not in d for d in data['dispositions'].values()))
        self.assertEqual(data['schema_version'],s.SCHEMA)

    def test_status_independent_of_retrieval(self):
        path=self.root/'output/R/audit.json';before=path.read_bytes()
        try:
            a=s.unseal(json.loads(before));a['status']='passed';a['report']['retrieval_status']='passed'
            for p in a['profiles']:p['status']='passed'
            s.write_json(path,s.sealed(a),overwrite=True)
            run,work,c,md=self.newrun();result=s.finish(self.root,run)
            self.assertEqual(result['status'],'provisional');self.assertEqual(result['synthesis_status'],'provisional')
            self.assertIn('综合复查在同一上下文',(self.root/'output'/run/'synthesis.md').read_text())
            # Synthetic status-logic test; no claim of actual independent semantic review.
            run,work,c,md=self.newrun();c['review'].update(method='independent_context',first_context='fixture-A',second_context='fixture-B');c['review']['origin']='模拟隔离状态测试（非真实独立审查）';self.write(work,c,md)
            result=s.finish(self.root,run);self.assertEqual(result['status'],'passed');self.assertEqual(result['semantic_review'],'host_reported')
        finally:path.write_bytes(before)
        run,work,c,md=self.newrun();c['review'].update(method='independent_context',first_context='fixture-A',second_context='fixture-B');c['review']['origin']='模拟隔离状态测试';self.write(work,c,md)
        result=s.finish(self.root,run);self.assertEqual(result['status'],'provisional');self.assertEqual(result['synthesis_status'],'passed')

    def test_prepare_failure_does_not_leave_workdir(self):
        from unittest.mock import patch
        with patch.object(s,'save_record',side_effect=OSError('simulated write failure')):
            with self.assertRaises(OSError):s.prepare(self.root,'R','PREPFAIL',TASK)
        self.assertFalse((self.root/'output/.synthesize-PREPFAIL').exists())
        self.assertFalse(list((self.root/'output').glob('.prepare-*')))


    def test_unsupported_heading_variants_rejected(self):
        for line in ('  ##### 虚构第五级', '    ## 隐藏标题', '\t### 隐藏标题', '##\t隐藏标题', '===', '---', '> 引用块'):
            with self.subTest(line=line):
                self.invalid(lambda c,md:(c,self.replace_first_block(md,lambda b:b+'\n'+line)))
        self.invalid(lambda c,md:(c,md.replace('# 测试材料','# 测试材料 #')))
        self.invalid(lambda c,md:(c,'  '+md))

    def test_manual_citations_rejected_in_body_and_heading(self):
        for text in ('（虚构机构, 2026）[999]', '(Smith, 2026a)', '（机构, n.d.）', '[55–67]', '［1，2］'):
            with self.subTest(text=text):
                self.invalid(lambda c,md:(c,self.replace_first_block(md,lambda b:b+text)))
        self.invalid(lambda c,md:(c,md.replace('# 测试材料','# 测试材料[999]')))
        md=self.replace_first_block(self.md,lambda b:b.replace('增长6.5%','增长6.5%（2026年）',1))
        validate(self.c,md,self.es,TASK)

    def test_reserved_metadata_markers_rejected(self):
        for field,value in (('short_author','测试[!N002]'), ('title','测试**标题**'), ('author','测试['+next(iter(self.es))+']')):
            with self.subTest(field=field):
                def mutate(c,md):
                    c['references'][0][field]=value
                    return c,md
                self.invalid(mutate)

    def test_render_does_not_reinterpret_generated_markup(self):
        import re,collections
        c=copy.deepcopy(self.c)
        c['notes']=[{'id':'N002','text':'测试附注'}]
        c['references'][0]['short_author']='测试[!N002]'
        md=self.replace_first_block(self.md,lambda b:b+'[!N002]')
        # Deliberately bypass metadata validation to test renderer defense separately.
        _,h,p=render(c,md,self.es,TASK,self.snap)
        self.assertIn('测试[!N002]',h)
        self.assertEqual(h.count('id="note-back-2"'),1)
        self.assertTrue(all(n==1 for n in collections.Counter(re.findall(r'\bid="([^"]+)"',h)).values()))
        self.assertEqual(len(p['citation_groups']),len(list(s.GROUP.finditer(md))))

    def test_bold_preserves_original_citations_and_notes(self):
        c=copy.deepcopy(self.c); c['notes']=[{'id':'N002','text':'测试附注'}]
        md=self.replace_first_block(self.md,lambda b:'**'+b+'[!N002]**')
        validate(c,md,self.es,TASK)
        _,h,p=render(c,md,self.es,TASK,self.snap)
        self.assertIn('<strong>',h)
        self.assertIn('</sup></strong>',h)
        self.assertEqual(h.count('id="note-back-2"'),1)
        self.assertEqual(len(p['citation_groups']),len(list(s.GROUP.finditer(md))))

    def test_original_three_probes_block_finish(self):
        for case in ('heading','citation','metadata'):
            with self.subTest(case=case):
                run,work,c,md=self.newrun()
                if case=='heading': md=self.replace_first_block(md,lambda b:b+'\n  ##### 虚构第五级')
                elif case=='citation': md=self.replace_first_block(md,lambda b:b+'（虚构机构, 2026）[999]')
                else: c['references'][0]['short_author']='测试[!N002]'
                self.write(work,c,md)
                with self.assertRaises(ValueError): s.finish(self.root,run)
                self.assertFalse((self.root/'output'/run).exists())
                self.assertTrue(work.exists())


if __name__=='__main__':
    unittest.main(verbosity=2)
