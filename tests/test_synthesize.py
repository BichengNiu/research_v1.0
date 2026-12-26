import re
#!/usr/bin/env python3
"""Reproducible integration/regression tests. No LLM, no network. All economic inputs are synthetic.
Usage: python -m unittest discover -s tests -v
"""
import copy
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
from research_core.retrieve import plan, commit, finish as retrieve_finish
from research_core.common import read_record, RETRIEVE_VERSION
from research_core.validate import ATOM_VERSION, evidence_id
from research_core.selection import catalog, publish
from decimal import Decimal
from research_core import common as core
from research_core import document as s
from research_core.document import attribution as document_attribution, claims as document_claims, handoff as document_handoff, validate as document_validate
TASK = {'objective':'综合示例石油经济预测和增长动力','language':'zh-CN','scope_confirmation':'已核对合成测试主题覆盖所需范围','methods':['thematic','mechanism']}


def validate(c,md,es,task):
    return s.validate_candidate(c,s.parse_document(md,zh=task['language'].lower().startswith('zh')),es,task)


def render(c,md,es,task,snap):
    return s.render_publication(c,s.parse_document(md,zh=task['language'].lower().startswith('zh')),es,task,snap)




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
    (root/'sources/a.txt').write_text('天气晴朗。\n' if empty else '机构A预计2026年石油GDP增长6.5%。\n机构A认为石油增产是增长动力。\n',encoding='utf-8')
    if not empty:
        (root/'sources/b.txt').write_text('机构B预计2026年石油GDP增长7.2%。\n机构B认为生产配额放宽促进产出增长。\n',encoding='utf-8')
    return root


def retrieval(root, run, objective='Fixture research question', *, partial=False):
    catalog_run = run + '-catalog'
    p=plan(str(root),catalog_run)
    for i,j in enumerate(p['jobs']):
        if partial and i>0:
            continue
        if j['action']=='reuse':
            continue
        doc,checksum=read_record(root/'library/parsed'/(j['parse_key']+'.json'))
        es,rs=[],[]
        for ch in doc['chunks']:
            text=ch['text']; pred='预计' in text; cs=[]
            if text:
                value='6.5' if '6.5' in text else '7.2' if '7.2' in text else None
                e=dict(source=doc['source'],source_hash=doc['source_hash'],chunk_id=ch['chunk_id'],location=ch['location'],quote=text,quote_start=0,summary=text,subjects=['石油经济'],geography='示例经济体',reference_period='2026' if pred else 'unknown',indicator='石油GDP增速' if pred else '增长动力',value=value,unit='%' if pred else None,value_literal=value+'%' if pred else None,value_start=text.index(value+'%') if pred else None,basis=None,qualifier=None,original_institution='机构A' if '机构A' in text else '机构B',publication_date=None,report_label=doc['source'],relation_anchors=[],status='unverified',information_type='预测/估计数据' if pred else '分析解释',information_subtype='预测数据' if pred else '原因解释',taxonomy_version='taxonomy-1',classification_reason='未来量化预测' if pred else '来源解释增长动力',attribute_tags=[])
                e['id']=evidence_id(e); es.append(e); cs=[e['id']]
            decision='include' if cs else 'exclude'
            rs.append(dict(chunk_id=ch['chunk_id'],first_pass=dict(decision=decision,candidates=cs,reason='合成夹具既定判断'),second_pass=dict(decision=decision,candidates=cs,reason='合成夹具模拟判断'),final_ids=cs,numeric_dispositions=[],unresolved=[]))
        bundle=dict(atom_version=ATOM_VERSION,parse_checksum=checksum,retrieval_version=RETRIEVE_VERSION,review_method='same_context',review_provenance={'origin':'确定性合成测试模拟记录，非实际语义复查'},evidence=es,reviews=rs)
        commit(root,catalog_run,j['key'],bundle)
    audit = retrieve_finish(root,catalog_run,allow_partial=partial)
    if not partial:
        _, _, atoms, checksum = catalog(root,catalog_run)
        publish(root,run,catalog_run,objective,
                {eid: dict(role='direct', reason='Fixture decision') for eid in atoms}, catalog_hash=checksum)
    return audit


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
            units.append({'id':uid,'statement':quote,'evidence_ids':eids})
            unit_ids.append(uid)
            for eid in eids: dispositions[eid]={'status':'included','important':True}
        body='。'.join(q.rstrip('。')+''.join(f'[{eid}]' for eid in eids) for q,eids in by_quote.items())+'。'
        ps.append({'id':pid,'unit_ids':unit_ids})
        blocks.append(f'<!-- {pid} -->\n{body}')
    return {'abstract': (blocks[0].split('\n',1)[1] if blocks else ''),'units':units,'dispositions':dispositions,'paragraphs':ps,'review':{'method':'same_context','origin':'合成测试夹具对照，非独立模型复查','coverage_note':'检查全部测试记录的处置及映射','fidelity_note':'按测试原句组织，未改变预测性质','unresolved':[]},'limitations':['合成测试数据，非真实经济数据。'],'notes':[],'references':[{'author':a,'date':None,'title':None,'description':'合成测试原件 '+a,'provenance':'合成测试原件','evidence_ids':[e['id'] for e in es.values() if e['original_institution']==a]} for a in sorted({e['original_institution'] for e in es.values()})]}, '# 测试材料\n\n'+'\n\n'.join(blocks)+'\n'



def section_model(model, *, title="测试材料", topic="石油经济"):
    """Supply the standard one-topic planning and finalization responses for a small fixture."""
    def generate(prompt, payload, **options):
        if prompt.startswith("Plan one coherent"):
            return {"title": title, "topics": [topic]}
        if prompt.startswith("Audit reviewed sections"):
            return {"issues": []}
        if prompt.startswith("Check the supplied editable limitations"):
            return {"stale": {}}
        if prompt.startswith("Synthesize global abstract"):
            blocks = payload["sections"][0]["blocks"]
            claims = next(block["claims"] for block in blocks if block["kind"] == "paragraph")
            return {"abstract": [{key: claim[key] for key in ("text", "evidence_ids")} for claim in claims]}
        return model(prompt, payload, **options)
    return generate


def abstract_claims(text):
    result, previous = [], 0
    for group in s.GROUP.finditer(text):
        claim = s.CLAIM_EDGE.sub('',text[previous:group.start()]).strip()
        result.append(dict(text=claim,evidence_ids=s.CITE.findall(group.group())))
        previous = group.end()
    return result


def model_draft(candidate, markdown):
    document = s.parse_document(markdown, zh=True)
    units = {row['id']:row for row in candidate['units']}
    paragraphs = {row['id']:row['unit_ids'] for row in candidate['paragraphs']}
    blocks = []
    for kind, row in document['order'][1:]:
        if kind == 'heading':
            title = re.sub(r'^(?:[一二三四五六七八九十百]+、|（[^）]+）|[0-9]+\. )','',row['title'])
            blocks.append(dict(kind='heading', level=row['level'], text=title))
        else:
            blocks.append(dict(kind='paragraph',claims=[
                dict(text=units[uid]['statement'],evidence_ids=units[uid]['evidence_ids'])
                for uid in paragraphs[row]]))
    return dict(title=document['tree'][0]['title'],blocks=blocks,abstract=abstract_claims(candidate['abstract']),
                important_evidence=[eid for eid,d in candidate['dispositions'].items() if d['important']],
                omissions={eid:d['reason'] for eid,d in candidate['dispositions'].items() if d['status']=='omitted'},
                limitations=list(candidate['limitations']))



class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(); base=Path(cls.tmp.name)
        cls.root=project(base/'normal')
        cls.a= retrieval(cls.root,'R')
        cls.snap,cls.es=s.upstream(cls.root,'R'); cls.c,cls.md=candidate(cls.es)
        cls.counter=0

    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()

    def newrun(self, root=None, retrieve='R', task=None):
        root=root or self.root
        Tests.counter+=1; run=f'S{Tests.counter:03}'
        s.prepare(root,retrieve,run,task or TASK)
        _,work=core.run_paths(root,run,'synthesize')
        _,es=s.upstream(root,retrieve)
        c,md=candidate(es)
        self.write(work,c,md)
        return run,work,c,md

    def write(self,work,c,md):
        core.write_json(work/'candidate.json',c,overwrite=True); (work/'candidate.md').write_text(md,encoding='utf-8')

    def invalid(self,mutate):
        c,md=copy.deepcopy(self.c),self.md
        c,md=mutate(c,md)
        with self.assertRaises(ValueError): validate(c,md,self.es,TASK)


    def test_structured_draft_compiles_one_source_of_truth(self):
        evidence = self.es
        first, second = list(evidence)[:2]
        claim = lambda eid: dict(text=evidence[eid]['quote'], evidence_ids=[eid])
        draft = dict(title='研究材料', blocks=[
            dict(kind='heading', level=2, text='关键事实'),
            dict(kind='paragraph',claims=[claim(first),claim(second)]),
            dict(kind='table',headers=['说明','内容'],rows=[
                dict(cells=['第二项',claim(second)['text']],evidence_ids=[second])])],
            abstract=[claim(first), claim(second)],
            important_evidence=[first,second], omissions={eid:'不在测试范围' for eid in evidence if eid not in (first,second)},
            limitations=[])
        compiled, md = s.compile_draft(draft,evidence,TASK,self.c['review'])
        compiled['references'] = [{**row,'evidence_ids':[eid for eid in row['evidence_ids'] if eid in (first,second)]}
                                  for row in self.c['references'] if any(eid in (first,second) for eid in row['evidence_ids'])]
        doc = s.parse_document(md,zh=True)
        stats = s.validate_candidate(compiled,doc,evidence,TASK)
        self.assertEqual(stats['paragraph_count'],2)
        self.assertEqual(stats['unit_count'],3)
        self.assertEqual(stats['disposition_coverage'],1.0)
        self.assertIn('## 一、关键事实',md)
        self.assertEqual(compiled['abstract'].count('。'),2)  # each claim is its own sentence
        self.assertEqual([refs for _,refs in s.block_claim_groups(doc['blocks']['P001'],'P001')],[[first],[second]])
        self.assertEqual(compiled['paragraphs'][1]['unit_ids'],['S003'])
        self.assertEqual(compiled['units'][2]['statement'],'第二项 '+claim(second)['text'])
        self.assertEqual([refs for _,refs in s.block_claim_groups(doc['blocks']['P002'],'P002')],[[second]])
        self.assertEqual(len(doc['blocks']['P002']['rows'][2]),2)
        bad = copy.deepcopy(draft)
        bad['abstract'][0]['evidence_ids'] = ['E'+'f'*24]
        with self.assertRaisesRegex(ValueError,'unknown claim evidence'):
            s.compile_draft(bad,evidence,TASK,self.c['review'])
        bad = copy.deepcopy(draft)
        bad['omissions'] = {}
        with self.assertRaisesRegex(ValueError,'omissions'):
            s.compile_draft(bad,evidence,TASK,self.c['review'])
        redundant = copy.deepcopy(draft)
        redundant['omissions'][first] = '误列已引用证据'
        actual, actual_md = s.compile_draft(redundant,evidence,TASK,self.c['review'])
        expected, expected_md = s.compile_draft(draft,evidence,TASK,self.c['review'])
        self.assertEqual((actual, actual_md), (expected, expected_md))
        redundant['omissions']['E' + '0'*24] = '未知证据'
        with self.assertRaisesRegex(ValueError,'unknown omission'):
            s.compile_draft(redundant,evidence,TASK,self.c['review'])

    def test_table_rows_separate_cells_from_evidence(self):
        evidence = self.es
        eid = next(iter(evidence))
        row = dict(cells=['来源记录', evidence[eid]['quote']], evidence_ids=[eid])
        table = dict(kind='table', headers=['来源','内容'], rows=[row])
        draft = dict(title='研究材料', blocks=[table],
                     abstract=[dict(text=evidence[eid]['quote'],evidence_ids=[eid])],
                     important_evidence=[eid], omissions={e:'范围外' for e in evidence if e!=eid},
                     limitations=[])
        candidate, md = s.compile_draft(draft,evidence,TASK,self.c['review'])
        self.assertEqual(candidate['units'][0]['evidence_ids'],[eid])
        self.assertEqual([refs for _,refs in s.block_claim_groups(s.parse_document(md,zh=True)['blocks']['P001'],'P001')],[[eid]])
        # The final cell may mark a nonapplicable field; support belongs to the entire row.
        with_gap = dict(draft, blocks=[dict(table, headers=['来源','内容','补充'],
                         rows=[dict(row,cells=[*row['cells'],'—'])])])
        gap_candidate, gap_md = s.compile_draft(with_gap,evidence,TASK,self.c['review'])
        gap_candidate['references'] = self.c['references']
        self.assertEqual(gap_candidate['units'][0]['statement'], ' '.join([*row['cells'],'—']))
        self.assertEqual(s.block_claim_groups(s.parse_document(gap_md,zh=True)['blocks']['P001'],'P001'),
                         [(gap_candidate['units'][0]['statement'],[eid])])
        invalid_rows = [
            ([dict(row,cells=['—','—'])], 'empty claim'),
            ([['来源记录', evidence[eid]['quote'], [eid]]], 'invalid table row'),
            ([dict(row,cells=[*row['cells'],eid])], 'table cells must match headers'),
            ([dict(row,cells=[row['cells'][0],eid])], 'table cells must not contain evidence IDs'),
            ([dict(row,evidence_ids=['E'+'f'*24])], 'unknown claim evidence'),
            ([dict(row,evidence_ids=[])], 'claim'),
            ([], 'table needs data rows'),
        ]
        for invalid, message in invalid_rows:
            with self.subTest(message=message):
                bad = dict(draft,blocks=[dict(table,rows=invalid)])
                with self.assertRaisesRegex(ValueError,message):
                    s.compile_draft(bad,evidence,TASK,self.c['review'])

    def test_empty_notes_are_removed_and_other_block_errors_are_aggregated(self):
        evidence = self.es
        eid = next(iter(evidence))
        claim = dict(text=evidence[eid]['quote'], evidence_ids=[eid])
        draft = dict(title='研究材料', blocks=[dict(kind='paragraph',claims=[dict(claim)]) for _ in range(3)],
                     abstract=[dict(text=claim['text'],evidence_ids=[eid])], important_evidence=[eid],
                     omissions={e:'范围外' for e in evidence if e != eid}, limitations=[])
        expected = s.compile_draft(copy.deepcopy(draft),evidence,TASK,self.c['review'])
        empty = copy.deepcopy(draft)
        for block in empty['blocks']:
            block['note'] = None
            block['claims'][0]['note'] = None
        self.assertEqual(s.compile_draft(empty,evidence,TASK,self.c['review']), expected)
        self.assertEqual(empty, draft)
        bad = copy.deepcopy(draft)
        bad['blocks'][0]['note'] = '[E' + 'f'*24 + ']'
        bad['blocks'][2]['claims'] = []
        with self.assertRaisesRegex(ValueError,r"block:0:.*invalid plain text: note.*block:2:.*body block needs a claim"):
            s.compile_draft(bad,evidence,TASK,self.c['review'])

    def test_model_fields_cannot_add_unmapped_content_or_evidence(self):
        evidence = self.es
        first, second = list(evidence)[:2]
        claim = dict(text=evidence[first]['quote'], evidence_ids=[first],
                     unexpected={'text':'未映射断言','evidence_ids':[second]})
        block = dict(kind='paragraph', claims=[claim], id='model-generated')
        draft = dict(title='研究材料', blocks=[block], abstract=[dict(text=claim['text'],evidence_ids=[first])],
                     important_evidence=[first], omissions={eid:'范围外' for eid in evidence if eid!=first},
                     limitations=[], type='section')
        s.draft_fields(draft, ('title','blocks','abstract','important_evidence','omissions','limitations'))
        candidate, md = s.compile_draft(draft,evidence,TASK,self.c['review'])
        self.assertEqual(set(claim),{'text','evidence_ids'})
        self.assertEqual(set(block),{'kind','claims'})
        self.assertNotIn('type',draft)
        self.assertNotIn('未映射断言',md)
        self.assertEqual(candidate['dispositions'][second]['status'],'omitted')
        self.assertEqual(candidate['units'][0]['evidence_ids'],[first])
        invalid = {'kind':'heading','level':2,'title':'错误字段'}
        with self.assertRaisesRegex(ValueError,"missing fields.*text"):
            s.draft_fields(invalid, ('kind','level','text'), label='heading')
        self.assertIn('title',invalid)

    def test_paragraph_note_keeps_its_scope_and_all_claim_citations(self):
        evidence = self.es
        first, second = list(evidence)[:2]
        claims = [dict(text=evidence[eid]['quote'], evidence_ids=[eid]) for eid in (first, second)]
        claims[0]['note'] = '首项口径说明'
        block = dict(kind='paragraph', claims=claims, note='整段共同口径说明')
        draft = dict(title='研究材料', blocks=[block],
                     abstract=[dict(text=claims[0]['text'], evidence_ids=[first])],
                     important_evidence=[first, second], omissions={eid:'范围外' for eid in evidence
                     if eid not in (first,second)}, limitations=[])
        candidate, md = s.compile_draft(draft,evidence,TASK,self.c['review'])
        self.assertEqual(candidate['notes'],[dict(id='N001',text='首项口径说明'),
                         dict(id='N002',text='整段共同口径说明')])
        self.assertTrue(md.rstrip().endswith('。[!N002]'))
        self.assertEqual(s.block_claim_groups(s.parse_document(md,zh=True)['blocks']['P001'],'P001'),
                         [(unit['statement'].rstrip('。'),unit['evidence_ids']) for unit in candidate['units']])
        candidate['references'] = [{**row,'evidence_ids':[eid for eid in row['evidence_ids']
                                      if eid in (first,second)]} for row in self.c['references']
                                      if set(row['evidence_ids']) & {first,second}]
        s.validate_candidate(candidate,s.parse_document(md,zh=True),evidence,TASK)

    def test_table_and_list_notes_remain_separate_from_claim_notes(self):
        evidence = self.es
        first, second = list(evidence)[:2]
        claims = [dict(text=evidence[eid]['quote'], evidence_ids=[eid]) for eid in (first, second)]
        rows = [dict(cells=['来源', claim['text']], evidence_ids=claim['evidence_ids']) for claim in claims]
        rows[0]['note'] = '第一行口径'
        blocks = [dict(kind='table', headers=['类别','内容'], rows=rows, note='整表口径'),
                  dict(kind='ul', items=[[dict(claim)] for claim in claims], note='整组口径')]
        draft = dict(title='研究材料', blocks=blocks, abstract=[dict(claims[0])],
                     important_evidence=[first, second], omissions={eid:'范围外' for eid in evidence
                     if eid not in (first, second)}, limitations=[])
        candidate, md = s.compile_draft(draft,evidence,TASK,self.c['review'])
        document = s.parse_document(md,zh=True)
        self.assertEqual(document['blocks']['P001']['note'],'[!N002]')
        self.assertEqual(document['blocks']['P002']['note'],'[!N003]')
        self.assertEqual(len(candidate['units']),4)
        self.assertEqual([n['text'] for n in candidate['notes']],['第一行口径','整表口径','整组口径'])
        candidate['references'] = [{**row,'evidence_ids':[eid for eid in row['evidence_ids']
                                      if eid in (first,second)]} for row in self.c['references']
                                      if set(row['evidence_ids']) & {first,second}]
        s.validate_candidate(candidate,document,evidence,TASK)
        _, page, publication = render(candidate,md,evidence,TASK,self.snap)
        self.assertEqual(page.count('class="block-note"'),2)
        self.assertEqual(len(publication['citation_groups']),4)
        self.assertIn('</tbody></table>\n<p class="block-note">',page)
        self.assertIn('</ul>\n<p class="block-note">',page)

    def test_compiler_owns_contiguous_heading_levels(self):
        evidence = self.es
        eid = next(iter(evidence))
        claim = dict(text=evidence[eid]['quote'], evidence_ids=[eid])
        draft = dict(title='研究材料', blocks=[
            dict(kind='heading', level=3, text='第一主题'),
            dict(kind='paragraph', claims=[dict(claim)]),
            dict(kind='heading', level=4, text='子主题'),
            dict(kind='paragraph', claims=[dict(claim)]),
            dict(kind='heading', level=4, text='另一子主题'),
            dict(kind='paragraph', claims=[dict(claim)])],
            abstract=[dict(claim)], important_evidence=[eid],
            omissions={e:'范围外' for e in evidence if e!=eid}, limitations=[])
        candidate, md = s.compile_draft(draft,evidence,TASK,self.c['review'])
        self.assertEqual([row['level'] for row in s.parse_document(md,zh=True)['tree']], [1,2,3,3])
        self.assertEqual([b['level'] for b in draft['blocks'] if b['kind']=='heading'], [2,3,3])
        self.assertEqual(s.compile_draft(draft,evidence,TASK,self.c['review']), (candidate,md))

    def test_literal_absolute_value_survives_compilation_and_publication(self):
        evidence = self.es
        first, second = [eid for eid, row in evidence.items() if row['value']]
        formula = '机构A与机构B所列增长率之差为|7.2−6.5|个百分点'
        claim = dict(text=formula,evidence_ids=[first,second])
        draft = dict(title='比较',blocks=[dict(kind='paragraph',claims=[claim]),
            dict(kind='table',headers=['|差值|','内容'],rows=[
                dict(cells=['|数值|',formula],evidence_ids=[first,second])])],
            abstract=[dict(text=formula,evidence_ids=[first,second])],
            important_evidence=[first,second],omissions={eid:'范围外' for eid in evidence if eid not in (first,second)},
            limitations=[])
        compiled, md = s.compile_draft(draft,evidence,TASK,self.c['review'])
        compiled['references'] = [{**row,'evidence_ids':[eid for eid in row['evidence_ids'] if eid in (first,second)]}
                                  for row in self.c['references'] if any(eid in (first,second) for eid in row['evidence_ids'])]
        self.assertEqual(compiled['units'][0]['statement'],formula)
        self.assertIn(r'\|7.2−6.5\|',md)
        doc = s.parse_document(md,zh=True)
        self.assertEqual(doc['blocks']['P001']['kind'],'paragraph')
        self.assertEqual(len(doc['blocks']['P002']['rows'][2]),2)
        s.validate_candidate(compiled,doc,evidence,TASK)
        rendered, page, publication = render(compiled,md,evidence,TASK,self.snap)
        # Markdown keeps its literal-pipe escape; HTML uses the character reference.
        self.assertIn(r'\|7.2−6.5\|',rendered);self.assertIn(r'\|数值\|',rendered)
        self.assertIn('&#124;7.2−6.5&#124;',page);self.assertIn('&#124;数值&#124;',page)
        self.assertEqual(len(publication['citation_groups']),2)
        for invalid in ('<script>attack</script>', '[E'+'0'*24+']', '未映射\n新段'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError,'invalid plain text'):
                s.draft_text(invalid,'claim')

    def test_strict_json_both_readers(self):
        from research_core.common import decode
        for data in (b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":Infinity}', b'{"x":1e999}'):
            for reader in (decode,core.decode):
                with self.assertRaises(ValueError): reader(data)

    def test_corrupted_export_classification_rejected(self):
        f=self.root/'output/R/evidence.jsonl'; before=f.read_bytes()
        try:
            rows=before.splitlines(); e=core.decode(rows[0]); e['information_subtype']='INVALID'
            rows[0]=core.canonical(e); f.write_bytes(b'\n'.join(rows)+b'\n')
            with self.assertRaisesRegex(ValueError,'selection publication file mismatch'): s.upstream(self.root,'R')
        finally: f.write_bytes(before)

    def test_reuse_accepts_legacy_and_reconciled_review_disclosures(self):
        run,work,c,md=self.newrun()
        c['limitations']=[*c['limitations'],s.REVIEW_PREFIX+'预测性质不清楚']
        c['review']=dict(c['review'],unresolved=['预测性质不清楚'])
        self.write(work,c,md); s.finish(self.root,run)
        path=self.root/'output'/run/'synthesis.json'
        current=core.unseal(core.decode(path.read_bytes()))
        self.assertEqual(current['review_disclosure'],s.REVIEW_DISCLOSURE)
        s.reuse(self.root,'R',run,TASK)
        def rewrite(**changes):
            obj={k:v for k,v in current.items() if k!='review_disclosure'}
            obj['review']=dict(obj['review'],**changes)
            core.write_json(path,core.seal(obj),overwrite=True)
        # Before the marker, open findings lived only in limitations with an empty review.unresolved.
        rewrite(unresolved=[])
        s.reuse(self.root,'R',run,TASK)
        rewrite(unresolved=['预测性质不清楚'])
        with self.assertRaisesRegex(ValueError,'legacy publication with unresolved'): s.reuse(self.root,'R',run,TASK)

    def test_reuse_missing_disposition_rejected(self):
        run,_,_,_=self.newrun(); s.finish(self.root,run)
        path=self.root/'output'/run/'synthesis.json'
        obj=core.decode(path.read_bytes()); obj['dispositions'].pop(next(iter(obj['dispositions'])))
        core.write_json(path,obj,overwrite=True)
        with self.assertRaisesRegex(ValueError,'publication checksum mismatch'): s.reuse(self.root,'R',run,TASK)

    def test_independent_requires_distinct_ids(self):
        review=copy.deepcopy(self.c['review']); review['method']='independent_context'
        with self.assertRaisesRegex(ValueError,'distinct context'): s.validate_review(review)
        review.update(first_context='A',second_context='A')
        with self.assertRaisesRegex(ValueError,'distinct context'): s.validate_review(review)
        review['second_context']='B'; s.validate_review(review)


    def test_failed_publication_write_can_resume(self):
        from unittest.mock import patch
        from research_core import retrieve as r
        run='io-failure'; plan(self.root,run)
        real=r.atomic
        def fail(path,data):
            if path.name=='report.html': raise OSError('simulated disk failure')
            return real(path,data)
        with patch('research_core.retrieve.atomic',side_effect=fail):
            with self.assertRaises(OSError): retrieve_finish(self.root,run)
        self.assertFalse((self.root/'output'/run).exists())
        self.assertEqual({p.name for p in (self.root/'output'/('.retrieve-'+run)).iterdir()},{'plan.json'})
        self.assertEqual(retrieve_finish(self.root,run)['status'],'provisional')
        self.assertEqual(r.verify_run(self.root,run)['status'],'provisional')

    def test_verify_run_corrupt_report(self):
        from research_core.retrieve import verify_run
        f=self.root/'output/R/report.html'; before=f.read_bytes()
        try:
            f.write_bytes(before+b'\n')
            with self.assertRaisesRegex(ValueError,'selection publication file mismatch'): verify_run(self.root,'R')
        finally: f.write_bytes(before)

    def test_web_import_rejects_symlink_root_and_subdirectory(self):
        from research_core.ingest import import_web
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
        from research_core.ingest import import_web, SCHEMA
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); sources=root/'sources'; store=root/'library/web'; url='https://example.com/a'
            capture=root/'capture.json'
            core.write_json(capture,dict(schema=SCHEMA,url=url,title='Example',publisher='Example',publication_date=None,language='en',canonical_hint=None,capture_kind='host_rendered',status='parsed',issues=[],assets=[],units=[{'kind':'paragraph','text':'A complete sample paragraph.'}]))
            self.assertEqual(import_web(url,sources,store,host=capture)['status'],'parsed')
            capture.write_text('invalid',encoding='utf-8')
            result=import_web(url,sources,store,refresh=True,host=capture)
            self.assertEqual(result['status'],'failed')
            self.assertEqual(core.decode((sources/result['path']).read_bytes())['status'],'failed')
            def fail(url): raise OSError('synthetic failure')
            self.assertNotEqual(import_web(url,sources,store,fetcher=fail)['action'],'reuse_snapshot')

    def test_removed_review_mode_rejected(self):
        from research_core.common import read_record
        p=plan(self.root,'review-mode'); j=p['jobs'][0]
        doc,checksum=read_record(self.root/'library/parsed'/(j['parse_key']+'.json'))
        bundle,_=read_record(self.root/'library/atoms'/(j['key']+'.json'))
        bundle['review_method']='replay'
        self.assertEqual(__import__('research_core.validate',fromlist=['validate']).validate(doc,bundle,parsed_checksum=checksum)['status'],'blocked')

    def test_numeric_token_boundaries_and_fullwidth(self):
        from research_core.validate import check_numeric
        for text,literal,value,unit,expected in [('增长6.5％','6.5％','6.5','%',True),('分别收缩6.3%和6.4%','6.4%','-6.4','%',True),('分别增长6.3%和6.4%','6.4%','-6.4','%',False),('增长16.5%','6.5%','6.5','%',False),('增长6.5%','6','6','%',False),('产量190万桶','190','190','万桶',False)]:
            problems=[]; e=dict(value_literal=literal,value=value,unit=unit,value_start=text.index(literal),qualifier=None,relation_anchors=[])
            check_numeric(e,text,0,len(text),problems.append)
            self.assertEqual(not problems,expected,(text,literal,problems))

    def test_audit_numeric_direction_and_change_type(self):
        from research_core.validate import numeric_meaning
        def atom(quote, literal='0.2%'):
            return dict(quote=quote, quote_start=4, value_start=4+quote.index(literal),
                        value_literal=literal)
        for quote, expected in [('GDP增长0.2%', ('up', False)),
                                ('GDP下降0.2%', ('down', False)),
                                ('GDP增速下降0.2%', ('down', True)),
                                ('GDP increased by 0.2%', ('up', False)),
                                ('GDP did not increase by 0.2%', None)]:
            with self.subTest(quote=quote):
                self.assertEqual(numeric_meaning(atom(quote)), expected)
        self.assertEqual(numeric_meaning(atom('GDP增长＋0.2%', '＋0.2%')), ('up', False))
        self.assertEqual(numeric_meaning(atom('GDP增速为−0.2%', '−0.2%')), ('level', True))
        self.assertIsNone(numeric_meaning(atom('GDP增长−0.2%', '−0.2%')))

    def test_failed_web_refresh_cannot_reuse_previous_capture(self):
        from research_core.ingest import import_web, SCHEMA
        from research_core.common import read_json
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); sources=root/'sources'; store=root/'library'/'web'
            url='https://example.com/article'
            capture=root/'capture.json'
            core.write_json(capture,dict(schema=SCHEMA,url=url,title='Example',publisher='Example',publication_date=None,language='en',canonical_hint=None,capture_kind='host_rendered',status='parsed',issues=[],assets=[],units=[{'kind':'paragraph','text':'A complete sample paragraph.'}]))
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
        data=json.loads((final/'synthesis.json').read_text(encoding='utf-8')); self.assertEqual(data['audit']['markdown_hash'],core.digest((final/'synthesis.md').read_bytes()))
        self.assertIn('未进行独立复查',(final/'synthesis.md').read_text(encoding='utf-8'))
        with self.assertRaises(ValueError): s.finish(self.root,run)
        self.assertEqual(s.upstream(self.root,'R')[0],self.snap)

    def test_retrieve_failed_report_does_not_publish(self):
        from unittest.mock import patch
        run='render-failure'
        plan(str(self.root),run)
        def blocked_render(*args,output_dir,**kwargs):
            folder=output_dir/'attachments';folder.mkdir()
            (folder/'test.txt').write_text('staged',encoding='utf-8')
            return '<html>blocked</html>',{'report_status':'blocked','issues':['synthetic render failure']}
        with patch('research_core.report.render',side_effect=blocked_render):
            result=retrieve_finish(str(self.root),run)
        self.assertEqual(result['status'],'blocked')
        self.assertEqual({f.name for f in (self.root/'output'/('.retrieve-'+run)).iterdir()},{'plan.json'})
        self.assertFalse((self.root/'output'/run).exists())
        self.assertEqual(retrieve_finish(str(self.root),run)['status'],'provisional')

    def test_reuse_rejects_unresolved_review(self):
        run,_,_,_=self.newrun();s.finish(self.root,run)
        path=self.root/'output'/run/'synthesis.json'
        data=json.loads(path.read_text(encoding='utf-8'));data['review']['unresolved']=['synthetic unresolved']
        obj=core.unseal(json.loads(path.read_text(encoding='utf-8'))); obj['review']=data['review']; core.write_json(path,core.seal(obj),overwrite=True)
        with self.assertRaisesRegex(ValueError,'unresolved semantic review'):
            s.reuse(self.root,'R',run,TASK)




    def test_body_and_unit_text_must_match(self):
        c=copy.deepcopy(self.c)
        c['units'][0]['statement']+='篡改'
        with self.assertRaisesRegex(ValueError,'claim text mismatch'):
            validate(c,self.md,self.es,TASK)
        md=self.replace_first_block(self.md,lambda b:'篡改'+b)
        with self.assertRaisesRegex(ValueError,'claim text mismatch'):
            validate(self.c,md,self.es,TASK)

    def test_table_label_is_part_of_mapped_claim(self):
        c=copy.deepcopy(self.c)
        c['units'][0]['statement']='增长 '+c['units'][0]['statement']
        md=self.replace_first_block(self.md,lambda b:'| 指标 | 数值 |\n| --- | --- |\n| 增长 | '+b+' |')
        validate(c,md,self.es,TASK)
        with self.assertRaisesRegex(ValueError,'claim text mismatch'):
            validate(c,md.replace('| 增长 |','| 下降 |'),self.es,TASK)

    def test_unit_mapped_exactly_once(self):
        c=copy.deepcopy(self.c)
        uid=c['paragraphs'][0]['unit_ids'][0]
        c['paragraphs'][0]['unit_ids'].append(uid)
        with self.assertRaisesRegex(ValueError,'duplicate entries'):
            validate(c,self.md,self.es,TASK)
        c=copy.deepcopy(self.c)
        c['paragraphs'][1]['unit_ids'].append(uid)
        with self.assertRaisesRegex(ValueError,'duplicate unit mapping'):
            validate(c,self.md,self.es,TASK)
        c=copy.deepcopy(self.c)
        first=c['paragraphs'][0]
        c['paragraphs'].append(dict(id='P003',unit_ids=first['unit_ids'][:]))
        body=self.md.split('<!-- P001 -->\n',1)[1].split('\n',1)[0]
        with self.assertRaisesRegex(ValueError,'duplicate unit mapping'):
            validate(c,self.md+'\n<!-- P003 -->\n'+body+'\n',self.es,TASK)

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
            c['units'].append({'id':'S999','statement':'测试','evidence_ids':[next(iter(self.es))]})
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

    def test_overlong_indivisible_clause_blocks_delivery(self):
        run,work,c,md=self.newrun()
        md=md.replace('<!-- P001 -->\n','<!-- P001 -->\n'+'测试正文'*100,1)
        c['units'][0]['statement']='测试正文'*100+c['units'][0]['statement']
        self.write(work,c,md)
        with self.assertRaisesRegex(ValueError, 'published paragraph exceeds'):
            s.finish(self.root,run)
        self.assertFalse((self.root/'output'/run).exists())

    def test_fact_coverage_uses_period_direction_and_indicator(self):
        cited = 'E' + '1' * 24
        equivalent = 'E' + '2' * 24
        other_metric = 'E' + '3' * 24
        other_period = 'E' + '4' * 24
        table = dict(original_institution='世界银行', indicator='服务业增速', reference_period='2026',
                     geography='unknown', unit='unknown', quote='| 服务业增速 | -4.7 |',
                     value_literal='-4.7', summary='服务业增速在2026年为-4.7%。')
        text = dict(table, reference_period='全年', geography='阿联酋', value_literal='4.7%', unit='%',
                    value_direction='down', summary='阿联酋服务业预计全年收缩4.7%。')
        evidence = {cited: text, equivalent: table, other_metric: dict(table, indicator='工业增速'),
                    other_period: dict(table, reference_period='2027')}
        units = [dict(statement='世界银行估计2026年工业增长2.0%、服务业收缩4.7%，预计2027年服务业回升。',
                      evidence_ids=[cited])]
        covered = s.covered_evidence(units, evidence)
        self.assertEqual(covered, {cited, equivalent})
        # Without a recorded direction the verbatim 4.7 is not the same fact as the table's -4.7.
        unsigned = {**evidence, cited: {k: v for k, v in text.items() if k != 'value_direction'}}
        self.assertEqual(s.covered_evidence(units, unsigned), {cited})
        stale = s.REVIEW_PREFIX + f'重要遗漏：没有写入2026年服务业预测（{equivalent}）。'
        still_open = s.REVIEW_PREFIX + f'重要遗漏：没有写入2027年服务业预测（{other_period}）。'
        limits, review = s.reconcile_review([stale, still_open], self.c['review'], covered, evidence)
        self.assertEqual(limits, [still_open])
        self.assertEqual(review['unresolved'], [still_open.removeprefix(s.REVIEW_PREFIX)])
        # A different recorded basis (环比 vs unrecorded) is a different fact, not covered by the cited one.
        other_basis = 'E' + '5' * 24
        self.assertEqual(s.covered_evidence(units, {**evidence, other_basis: dict(table, basis='环比')}),
                         {cited, equivalent})
        # Opposite bounds on the same figure (超过 vs 低于) are different facts.
        other_bound = 'E' + '6' * 24
        self.assertEqual(s.covered_evidence(units, {**evidence, other_bound: dict(table, qualifier='低于')}),
                         {cited, equivalent})
        # Paragraph revisions measure coverage on the candidate body, not on the yearless summary.
        candidate = dict(units=units, review=self.c['review'], dispositions={
            cited: dict(status='included', important=True),
            equivalent: dict(status='omitted', important=True, reason='表格重复'),
            other_period: dict(status='omitted', important=True, reason='不在范围')})
        limits, _ = s.current_disclosures([], candidate, evidence, True)
        self.assertEqual(limits, [s.omission_notice(table | dict(reference_period='2027'), '不在范围', True)])

    def test_basis_keeps_equal_figures_in_separate_sections(self):
        yoy = dict(original_institution='机构A', indicator='GDP增速', reference_period='2026年第一季度',
                   geography='阿联酋', unit='%', value_literal='3%', basis='同比', quote='同比增长3%', summary='同比增长3%')
        qoq = dict(yoy, basis='环比', quote='环比增长3%', summary='环比增长3%')
        evidence = {'Y': yoy, 'Q': qoq}
        paragraphs = [dict(id='P001', unit_ids=['S001']), dict(id='P002', unit_ids=['S002'])]
        units = {'S001': ('机构A称一季度同比增长3%', ['Y']), 'S002': ('机构A称一季度环比增长3%', ['Q'])}
        order = [('heading', dict(level=2, title='一、增长')), ('block', 'P001'),
                 ('heading', dict(level=2, title='二、季度动能')), ('block', 'P002')]
        s.validate_sections(dict(order=order), paragraphs, units, evidence)

    def test_quantitative_claim_rejects_unsupported_number_and_wrong_cited_material(self):
        eid = next(eid for eid, row in self.es.items() if row['value'] == '6.5')
        for statement, error in [
            ('机构A在2026年预计增长6.5%、7.2%', 'unsupported numbers'),
            ('机构A在2026年预计增长6.5%（所引资料：机构B）', 'cited material institution'),
        ]:
            with self.subTest(statement=statement), self.assertRaisesRegex(ValueError, error):
                s.validate_claim_support(statement, [eid], self.es, 'claim')

    def test_all_claim_support_errors_are_reported_together(self):
        def fail(text, refs, evidence, label):
            raise ValueError(label + ': unsupported test number')
        with patch.object(document_attribution, 'validate_claim_support', side_effect=fail), \
                patch.object(document_claims, 'validate_claim_support', side_effect=fail), \
                patch.object(document_validate, 'validate_claim_support', side_effect=fail):
            with self.assertRaises(ValueError) as caught:
                validate(self.c, self.md, self.es, TASK)
        message = str(caught.exception)
        for unit in self.c['units']:
            self.assertIn(unit['id'], message)

    def test_claim_numbers_may_come_from_table_header_and_release_date(self):
        row = dict(original_institution='世界银行', quote='| 实际GDP增速 | 6.2 | 9.5 |', value_literal='9.5',
                   reference_period='unknown', publication_date='2026-10',
                   relation_anchors=[dict(quote='| 指标 | 2026 | 2027 |', chunk_id='C', quote_start=0)])
        s.validate_claim_support('世界银行2026年10月预计2027年增长9.5%', ['T'], {'T': row}, 'claim')
        with self.assertRaisesRegex(ValueError, 'unsupported numbers.*2028'):
            s.validate_claim_support('世界银行预计2028年增长9.5%', ['T'], {'T': row}, 'claim')

    def test_sections_reject_duplicate_headings_and_report_repeated_facts(self):
        eid = next(eid for eid, row in self.es.items() if row['value'] == '6.5')
        duplicate = 'E' + 'a' * 24
        evidence = {**self.es, duplicate: self.es[eid]}
        paragraphs = [dict(id='P001', unit_ids=['S001']), dict(id='P002', unit_ids=['S002'])]
        units = {'S001': (self.es[eid]['quote'], [eid]), 'S002': (self.es[eid]['quote'], [duplicate])}
        first = ('heading', dict(level=2, title='一、石油增产支撑增长，产能预测'))
        repeated = [first, ('block', 'P001'), ('heading', dict(level=2, title='二、财政收入')),
                    ('block', 'P002')]
        self.assertEqual(s.validate_sections(dict(order=repeated), paragraphs, units, evidence),
                         {('石油增产支撑增长，产能预测', '财政收入', '6.5%'): [('S002', duplicate)]})
        self.assertFalse(s.validate_sections(dict(order=repeated), paragraphs, units, evidence, body_only=True))
        duplicate_headings = [first, ('block', 'P001'),
                              ('heading', dict(level=2, title='二、石油增产支撑增长，油价变化')), ('block', 'P002')]
        for body_only in (False, True):
            with self.subTest(body_only=body_only), self.assertRaisesRegex(ValueError, 'duplicate section headings'):
                s.validate_sections(dict(order=duplicate_headings), paragraphs, units, evidence, body_only=body_only)
        nested = [first, ('heading', dict(level=3, title='（一）产量与产能')), ('block', 'P001'),
                  ('heading', dict(level=3, title='（二）财政收入')), ('block', 'P002')]
        self.assertFalse(s.validate_sections(dict(order=nested), paragraphs, units, evidence))

    def test_candidate_requires_one_localized_disclosure_per_section_pair_and_value(self):
        eid = next(eid for eid, row in self.es.items() if row['value'] == '6.5')
        duplicate = 'E' + 'a' * 24
        evidence = {eid: self.es[eid], duplicate: dict(self.es[eid], id=duplicate)}
        for language, titles, text, disclosure in [
            ('zh-CN', ('产量', '财政收入'), evidence[eid]['quote'],
             '跨节重复数据未能修复，待研究者复核：『产量』与『财政收入』均写入6.5%'),
            ('en', ('Output', 'Revenue'), '机构A forecasts oil GDP growth of 6.5%.',
             'Unresolved repeated data across sections, for researcher review: “Output” and “Revenue” both state 6.5%'),
        ]:
            with self.subTest(language=language):
                task = dict(TASK, language=language)
                first = dict(text=text, evidence_ids=[eid])
                later = dict(text=text, evidence_ids=[duplicate])
                draft = dict(title='Oil GDP', blocks=[
                    dict(kind='heading', level=2, text=titles[0]),
                    dict(kind='paragraph', claims=[first]),
                    dict(kind='heading', level=2, text=titles[1]),
                    dict(kind='paragraph', claims=[later, later]),
                ], abstract=[first], important_evidence=[], omissions={}, limitations=[])
                compiled, md = s.compile_draft(draft, evidence, task, self.c['review'])
                compiled['references'] = [dict(self.c['references'][0], evidence_ids=list(evidence))]
                with self.assertRaisesRegex(ValueError, 'repeated quantitative fact across sections must be disclosed'):
                    validate(compiled, md, evidence, task)
                parsed = s.parse_document(md, zh=language.startswith('zh'))
                repeats = document_validate.cross_section_repeats(
                    parsed, compiled['paragraphs'],
                    {u['id']: (u['statement'], u['evidence_ids']) for u in compiled['units']}, evidence)
                self.assertEqual(len({uid for uid, _ in next(iter(repeats.values()))}), 2)
                compiled['limitations'] = document_validate.repeat_disclosures(repeats, language.startswith('zh'))
                self.assertEqual(compiled['limitations'], [disclosure])
                self.assertNotRegex(disclosure, r'\b[SE]\d+')
                self.assertFalse(disclosure.startswith(s.REVIEW_PREFIX))
                validate(compiled, md, evidence, task)
                published, _, _ = render(compiled, md, evidence, task, self.snap)
                self.assertEqual(published.count(disclosure), 1)

    def test_relayed_figure_keeps_its_citation_chain(self):
        row = dict(original_institution='摩根大通', attribution='ISPI', quote='ISPI援引摩根大通预测，增长9.5%。',
                   value_literal='9.5%', unit='%', reference_period='2027')
        evidence = {'R': row}
        self.assertEqual(list(s.attribution_targets('预计2027年增长9.5%', ['R'], evidence, True)), ['ISPI转引摩根大通'])
        self.assertEqual(list(s.attribution_targets('摩根大通预计2027年增长9.5%', ['R'], evidence, True)), ['ISPI转引'])
        self.assertEqual(s.attributed('摩根大通预计2027年增长9.5%', s.attribution_targets(
            '摩根大通预计2027年增长9.5%', ['R'], evidence, True), True), '摩根大通预计2027年增长9.5%（ISPI转引）')
        self.assertFalse(s.attribution_targets('ISPI援引摩根大通预计2027年增长9.5%', ['R'], evidence, True))
        s.validate_claim_support('预计2027年增长9.5%（所引资料：ISPI转引摩根大通）', ['R'], evidence, 'claim')
        with self.assertRaisesRegex(ValueError, 'cited material institution'):
            s.validate_claim_support('预计2027年增长9.5%（所引资料：ISPI）', ['R'], evidence, 'claim')
        reference = dict(evidence_ids=['R'])
        self.assertEqual(s.cited_institutions(reference, {'R': dict(row, publication_date='2026年10月')}, True),
                         'ISPI转引摩根大通（2026-10）')

    def test_value_direction_rejects_sign_flips(self):
        row = dict(original_institution='IMF', quote='IMF预计，阿联酋经济将在2026年收缩3.9%。', value_literal='3.9%',
                   unit='%', reference_period='2026', value_direction='down')
        evidence = {'D': row}
        for statement in ('IMF预计2026年经济收缩3.9%', 'IMF预计2026年经济增速为-3.9%'):
            s.validate_claim_support(statement, ['D'], evidence, 'claim')
        with self.assertRaisesRegex(ValueError, 'direction contradicts'):
            s.validate_claim_support('IMF预计2026年经济增长3.9%', ['D'], evidence, 'claim')
        up = {'U': dict(row, quote='IMF预计2027年增长7.7%。', value_literal='7.7%', value_direction='up')}
        with self.assertRaisesRegex(ValueError, 'direction contradicts'):
            s.validate_claim_support('IMF预计2027年经济收缩7.7%', ['U'], up, 'claim')
        # The verb nearest the amount governs it; an earlier contraction in the clause does not.
        growth = {'G': dict(row, quote='IMF预计，阿联酋经济在2026年收缩后，2027年将增长3.9%。', value_direction='up')}
        s.validate_claim_support('IMF预计阿联酋经济在2026年收缩之后将于2027年实现3.9%的增长', ['G'], growth, 'claim')
        s.validate_claim_support('IMF预计阿联酋经济2027年由收缩转为3.9%的正增长', ['G'], growth, 'claim')
        s.validate_claim_support('IMF预计阿联酋经济2026年负增长3.9%', ['D'], evidence, 'claim')
        with self.assertRaisesRegex(ValueError, 'direction contradicts'):
            s.validate_claim_support('IMF预计阿联酋经济2026年将有3.9%的增长', ['D'], evidence, 'claim')
        english = {'E': dict(row, quote='IMF expects GDP grew 3.9% in 2026.', value_direction='up')}
        s.validate_claim_support('IMF said GDP grew by 3.9% in 2026', ['E'], english, 'claim')
        for reversed_claim in ('IMF said GDP declined 3.9% in 2026', 'IMF expects a 3.9% contraction in 2026'):
            with self.subTest(claim=reversed_claim), self.assertRaisesRegex(ValueError, 'direction contradicts'):
                s.validate_claim_support(reversed_claim, ['E'], english, 'claim')

    def test_hyphenated_ranges_are_not_negative_values(self):
        upward = dict(original_institution='IMF', quote='IMF预计2027年增长3%-4%。', value_literal='3%-4%',
                      unit='%', reference_period='2027', value_direction='up')
        s.validate_claim_support('IMF预计2027年增长3%-4%', ['R'], {'R': upward}, 'claim')
        low, high = (dict(upward, quote=f'IMF预计2027年增长{n}%。', value_literal=f'{n}%') for n in (3, 4))
        s.validate_claim_support('IMF预计2027年增长3%-4%', ['L', 'H'], {'L': low, 'H': high}, 'claim')
        self.assertEqual(s.amount_tokens('2026-2027年增速为-3.9%'), [2026, 2027, Decimal('-3.9')])

    def test_release_dates_are_normalized_or_rejected(self):
        self.assertEqual([s.release_date(v) for v in ('2026年10月', '2026年3月5日', '2026-10', None, 'unknown')],
                         ['2026-10', '2026-03-05', '2026-10', None, None])
        for value in ('2026年13月', '2026-02-30', '春季报告'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'invalid cited publication date'):
                s.release_date(value)

    def test_malformed_abstract_ids_raise_contract_error(self):
        with self.assertRaisesRegex(ValueError, 'abstract claim'):
            s.render_abstract([dict(text='预测增长', evidence_ids=[{}])], self.es, True,
                              self.c['units'], self.c['paragraphs'], self.md)

    def test_method_extraction_keeps_bold_span_and_month_words(self):
        text = '机构预计复苏；**市场恢复；本节保持原有说明**；预测口径不宜合并'
        self.assertEqual(s.split_meta(text), ('机构预计复苏；**市场恢复；本节保持原有说明**', ['预测口径不宜合并']))
        self.assertEqual(s.periods('market grew in March and Sept.'), {('month', 3), ('month', 9)})
        self.assertFalse(s.periods('market conditions may change'))

    def test_invalid_source_metadata_blocks_without_rewriting(self):
        eid = self.c['references'][0]['evidence_ids'][0]
        for key, value in [('original_institution', '报告'), ('original_institution', '世界银行-宏观经济与贫困展望：'),
                           ('attribution', 'Emirates NBD认为'), ('publication_date', '春季报告')]:
            evidence = {**self.es, eid: dict(self.es[eid], **{key: value})}
            with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, 'invalid cited'):
                s.validate_publication(self.c, self.md, evidence, set(evidence))

    def test_rendered_paragraph_limit_includes_bibliography_labels(self):
        body = '甲' * 180 + '。' + '乙' * 180 + '。'
        self.assertEqual(s.prose_parts(body, True), [body])
        self.assertEqual(len(s.prose_parts(body, True, length=lambda text: len(text) + 50 * text.count('。'))), 2)

    def test_limitation_cannot_deny_both_topics_with_cited_evidence(self):
        evidence = {
            'trade': dict(relevance='direct', reference_period='2026', summary='非石油贸易额增长13.1%', quote='贸易数据'),
            'flows': dict(relevance='direct', reference_period='2026', summary='供应链冲击造成资本流动风险', quote='资本流动'),
        }
        covered = set(evidence)
        stale = '现有材料未提供2026年贸易和资本流动风险的直接证据。'
        valid = stale.replace('2026', '2028')
        limits, _ = s.reconcile_review([stale, valid], self.c['review'], covered, evidence)
        self.assertEqual(limits, [valid])
        # Missing data is answered only by a cited figure, not by a source saying it is unpublished.
        gap = '现有材料未提供2026年资本充足率的直接数据。'
        unpublished = {'car': dict(relevance='direct', reference_period='2026', summary='资本充足率数据尚未公布',
                                   quote='央行尚未公布资本充足率数据')}
        self.assertEqual(s.reconcile_review([gap], self.c['review'], {'car'}, unpublished)[0], [gap])
        figure = {'car': dict(relevance='direct', reference_period='2026', summary='银行业资本充足率为17.5%',
                              quote='资本充足率为17.5%', value_literal='17.5%', value='17.5', quote_start=40, value_start=46)}
        self.assertEqual(s.reconcile_review([gap], self.c['review'], {'car'}, figure)[0], [])
        # A figure for another indicator that merely mentions the topic does not supply it.
        liquidity = {'lcr': dict(relevance='direct', reference_period='2026', summary='流动性覆盖率为150%',
                                 quote='流动性覆盖率为150%，资本充足率保持稳健', value_literal='150%', value='150',
                                 quote_start=0, value_start=7)}
        self.assertEqual(s.reconcile_review([gap], self.c['review'], {'lcr'}, liquidity)[0], [gap])
        self.assertEqual(s.reconcile_review([gap], self.c['review'], {'lcr'},
                                            {'lcr': dict(liquidity['lcr'], indicator='流动性覆盖率')})[0], [gap])
        # The atom's anchor decides which repeated figure it is: 2.1% here is the NPL ratio, not capital adequacy.
        repeated = dict(relevance='direct', reference_period='2026', summary='不良贷款率为2.1%', value_literal='2.1%',
                        value='2.1', quote='资本充足率稳健，净息差为2.1%；不良贷款率为2.1%', quote_start=0)
        npl = {'npl': dict(repeated, value_start=repeated['quote'].rindex('2.1%'))}
        self.assertEqual(s.reconcile_review([gap], self.c['review'], {'npl'}, npl)[0], [gap])
        unanchored = {'npl': {k: v for k, v in repeated.items() if k != 'quote_start'}}
        self.assertEqual(s.reconcile_review([gap], self.c['review'], {'npl'}, unanchored)[0], [gap])
        # A qualitative table cell keeps its literal but supplies no figure.
        cell = {'car': dict(figure['car'], value=None, value_literal='小幅上升', quote='| 资本充足率 | 小幅上升 |',
                            quote_start=0, value_start=10)}
        self.assertEqual(s.reconcile_review([gap], self.c['review'], {'car'}, cell)[0], [gap])

    def test_publication_combines_adjacent_source_and_reference_labels(self):
        c, md = copy.deepcopy(self.c), self.md
        unit = c['units'][0]
        issuer = self.es[unit['evidence_ids'][0]]['original_institution']
        old = unit['statement'].rstrip('。\n')
        label = f'（所引资料：{issuer}）'
        unit['statement'] = old + label
        md = md.replace(old, unit['statement'], 1)
        published, _, details = render(c, md, self.es, TASK, self.snap)
        self.assertNotIn(label + '（', published)
        self.assertTrue(details['citation_groups'][0]['label'].startswith(f'（所引资料：{issuer}；'))

    def test_important_omission_disclosed(self):
        run,work,c,md=self.newrun()
        removed=set(c['paragraphs'].pop()['unit_ids']); omitted_ids=[eid for u in c['units'] if u['id'] in removed for eid in u['evidence_ids']]; c['units']=[u for u in c['units'] if u['id'] not in removed]
        for eid in omitted_ids: c['dispositions'][eid]={'status':'omitted','important':True,'reason':'合成测试：模拟用户明确要求仅保留预测段落'}
        c['limitations'],c['review']=s.current_disclosures(c['limitations'],c,self.es,True)
        md=md.split('<!-- P002 -->')[0];
        for ref in c['references']: ref['evidence_ids']=[e for e in ref['evidence_ids'] if e not in omitted_ids]
        self.write(work,c,md)
        result=s.finish(self.root,run); self.assertEqual(result['important_inclusion_rate'],.5)
        self.assertIn('未纳入的重要证据',(self.root/'output'/run/'synthesis.md').read_text(encoding='utf-8'))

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
            data=core.unseal(json.loads(before)); data['skill_version']='invalid-version'; core.write_json(path,core.seal(data),overwrite=True)
            with self.assertRaisesRegex(ValueError,'unsupported Retrieve version'): s.upstream(self.root,'R')
            data=core.unseal(json.loads(before)); data['evidence_count']=9; core.write_json(path,core.seal(data),overwrite=True)
            with self.assertRaisesRegex(ValueError,'selection audit differs from frozen input'): s.upstream(self.root,'R')
        finally: path.write_bytes(before)

    def test_duplicate_evidence_id(self):
        path=self.root/'output/R/evidence.jsonl'; before=path.read_bytes()
        try:
            path.write_bytes(before+before.splitlines()[0]+b'\n')
            with self.assertRaisesRegex(ValueError,'selection publication file mismatch'): s.upstream(self.root,'R')
        finally: path.write_bytes(before)

    def test_plan_checksum(self):
        path=self.root/'output/R-catalog/plan.json'; before=path.read_bytes()
        try:
            data=json.loads(before); data['payload']['skill_version']='invalid-version'; core.write_json(path,data,overwrite=True)
            with self.assertRaisesRegex(ValueError,'(?:checksum|file hash) mismatch'): s.upstream(self.root,'R')
        finally: path.write_bytes(before)

    def test_report_failure_does_not_raise_status(self):
        # Explicit mutation is a synthetic negative contract test, not a real report failure.
        path=self.root/'output/R/audit.json'; before=path.read_bytes()
        try:
            data=core.unseal(json.loads(before)); data['report']['report_status']='blocked'; data['report']['issues']=['模拟报告验收失败']; data['status']='blocked'; core.write_json(path,core.seal(data),overwrite=True)
            with self.assertRaisesRegex(ValueError,'selection audit differs from frozen input'): s.prepare(self.root,'R','RFAIL',TASK)
            self.assertFalse((self.root/'output/RFAIL').exists())
            self.assertFalse((self.root/'output/.synthesize-RFAIL').exists())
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
        path=self.root/'output'/run; h=(path/'synthesis.html').read_text(encoding='utf-8'); l=Links(); l.feed(h)
        self.assertEqual(len(l.ids),len(set(l.ids)));self.assertTrue(set(l.targets)<=set(l.ids));self.assertNotIn('说明与局限',h)
        self.assertEqual(json.loads((path/'synthesis.json').read_text(encoding='utf-8'))['audit']['html_hash'],core.digest((path/'synthesis.html').read_bytes()))
    def test_metadata_year_and_apa_types(self):
        c,md=copy.deepcopy(self.c),self.md
        r=c['references'][0];r.update(date='2026',title='Synthetic paper',type='journal_article',container='Synthetic Journal',volume='8',issue='2',pages='10–21',short_author='A',url='https://example.invalid/paper')
        validate(c,md,self.es,TASK);m,h,p=render(c,md,self.es,TASK,self.snap)
        self.assertIn('（<a href="#ref-1">A，2026，第1行</a>）',h);self.assertIn('<i>Synthetic Journal</i>, <i>8</i>(2), 10–21.',h)
        self.assertIn('（A，2026，第1行）',m);self.assertIn('*Synthetic Journal*, *8*(2), 10–21.',m)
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
        c['units'].remove(selected[1])
        selected[0]['statement']='机构A和机构B分别预测增长6.5%和7.2%'
        md=self.replace_first_block(md,lambda b:selected[0]['statement']+''.join('['+e+']' for e in eids)+'。')
        validate(c,md,self.es,TASK);_,h,publication=render(c,md,self.es,TASK,self.snap)
        # Each cited work keeps its own link and source position within one citation.
        self.assertIn('（<a href="#ref-1">机构A，第1行</a>；<a href="#ref-2">机构B，第1行</a>）',h)
        self.assertEqual(publication['citation_groups'][0]['label'],'（机构A，第1行；机构B，第1行）')
        self.assertEqual(len(publication['citation_groups'][0]['reference_numbers']),2)
        self.assertTrue(all(c['dispositions'][eid]['status']=='included' for eid in eids))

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
        with self.assertRaisesRegex(ValueError,'duplicate JSON key'): core.decode('{"a":1,"a":2}')

    def test_structured_abstract_preserves_multisentence_evidence_mapping(self):
        first, second = list(self.es)[:2]
        for zh, statement in (
                (True, '第一项事实。第二项事实；第三项事实。'),
                (False, 'First fact. Second fact; third fact.')):
            with self.subTest(zh=zh):
                claims = [dict(text=statement, evidence_ids=[first, second])]
                rendered = s.render_claims(claims, self.es, zh)
                self.assertEqual(s.CITE.sub('', rendered), statement)
                s.validate_abstract(rendered, {first, second}, self.es)
                self.assertEqual([refs for _, refs in s.claim_groups(rendered, 'abstract')],
                                 [[first, second]])
                with self.assertRaisesRegex(ValueError, 'abstract citations must refer to included'):
                    s.validate_abstract(rendered, {first}, self.es)
                with self.assertRaisesRegex(ValueError, 'uncited trailing content'):
                    s.validate_abstract(rendered + 'Unmapped assertion', {first, second}, self.es)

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
        c['limitations'],c['review']=s.current_disclosures(c['limitations'],c,self.es,True)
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
        self.assertLess(m.index('**摘要**'),m.index('（机构A，第1行）'))
        abstract=h.split('<section class="abstract">',1)[1].split('</section>',1)[0]
        self.assertNotIn('<a ',abstract);self.assertNotIn('class="citation"',abstract)
        self.assertIn(s.CITE.sub('',self.c['abstract']),abstract)
        self.assertTrue(s.CITE.findall(self.c['abstract']))
        self.assertTrue(all(g['paragraph_id'] for g in p['citation_groups']))
        self.assertLess(h.index('class="abstract"'),h.index('class="logic-map"'))
        self.assertLess(h.index('class="logic-map"'),h.index('class="body-paragraph"'))
        self.assertLess(m.index('**摘要**'),m.index('## 逻辑架构图'))
        self.assertLess(m.index('## 逻辑架构图'),m.index('（机构A，第1行）'))
        self.assertNotIn('<',m)

    def test_empty_heading_rejected(self):
        self.invalid(lambda c,md:(c,md.replace('<!-- P001 -->','## 一、空章节\n## 二、有效章节\n<!-- P001 -->')))

    def test_unmapped_tail_heading_rejected(self):
        self.invalid(lambda c,md:(c,md+'\n## 一、空章节\n'))

    def test_leading_blanks_no_insertion_error(self):
        m,h,_=render(self.c,'\n\n'+self.md,self.es,TASK,self.snap)
        self.assertLess(m.index('**摘要**'),m.index('## 逻辑架构图'))
        self.assertLess(m.index('## 逻辑架构图'),m.index('（机构A，第1行）'))
        self.assertEqual(m.count('**摘要**'),1)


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
        l=Links();l.feed(h);self.assertEqual(l.hrefs,[n['id'] for n in tree]);self.assertTrue(set(l.hrefs)<=set(l.ids))
        # The Markdown outline is a plain nested list with the same labels and order.
        self.assertIn('\n'.join(['- 测试材料','  - 一、A','    - （一）B','      - 1. C','  - 二、D','    - （一）E']),m)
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
        c=copy.deepcopy(self.c)
        c['units'][0]['statement']='增长 '+c['units'][0]['statement']
        stats=validate(c,md,self.es,TASK)
        m,h,p=render(c,md,self.es,TASK,self.snap)
        self.assertEqual(stats['paragraph_count'],2)
        self.assertIn('<table>',h);self.assertIn('<ol>',h)
        self.assertEqual(len(p['citation_groups']),len(list(s.GROUP.finditer(md))))
        self.assertIn('| 增长 |',m)

    def test_reverse_index_is_derived_and_unknown_field_rejected(self):
        self.invalid(lambda c,md:(dict(c,dispositions={**c['dispositions'],next(iter(self.es)):{**c['dispositions'][next(iter(self.es))],'unit_ids':['S001']}}),md))
        validate(self.c,self.md,self.es,TASK)

    def test_note_keeps_reader_sentences_when_internal_wording_is_dropped(self):
        c = copy.deepcopy(self.c)
        c['notes'] = [{'id': 'N001', 'text': '单位为万元。该预测原句未明示地域。'},
                      {'id': 'N002', 'text': '该预测原句未明示地域。'}]
        published, _, _ = render(c, self.md.rstrip() + '[!N001][!N002]\n', self.es, TASK, self.snap)
        self.assertIn('〔注1〕', published)
        self.assertNotIn('〔注2〕', published)
        self.assertIn('单位为万元。', published)
        self.assertNotIn('未明示地域', published)

    def test_internal_sentence_removal_keeps_english_spacing(self):
        text = 'The unit is USD. See E0a1b2c3 for source. Growth slowed.'
        self.assertEqual(s.without_internal(text), 'The unit is USD. Growth slowed.')
        self.assertEqual(s.without_internal('See evidence_ids here. Growth slowed.'), 'Growth slowed.')

    def test_draft_review_findings_must_be_disclosed(self):
        draft = model_draft(self.c, self.md)
        finding = '预测性质不清楚'
        review = {**self.c['review'], 'unresolved': [finding]}
        with self.assertRaisesRegex(ValueError, 'must be disclosed in limitations'):
            s.compile_draft(draft, self.es, TASK, review)
        draft['limitations'] = [*draft['limitations'], s.REVIEW_PREFIX + finding]
        candidate, _ = s.compile_draft(draft, self.es, TASK, review)
        self.assertEqual(candidate['review']['unresolved'], [finding])

    def test_published_metadata_stored_once(self):
        run,work,c,md=self.newrun()
        c['notes']=[{'id':'N001','text':'测试口径'}]
        self.write(work,c,md.rstrip()+'[!N001]\n')
        s.finish(self.root,run)
        data=json.loads((self.root/'output'/run/'synthesis.json').read_text(encoding='utf-8'))
        self.assertNotIn('references',data);self.assertNotIn('notes',data)
        self.assertTrue(data['publication']['references'])
        self.assertEqual(sum(n['id']=='N001' for n in data['publication']['notes']),1)
        self.assertTrue(all('unit_ids' not in d for d in data['dispositions'].values()))
        self.assertEqual(data['schema_version'],s.SCHEMA)


    def test_prepare_failure_does_not_leave_workdir(self):
        from unittest.mock import patch
        with patch.object(document_handoff,'save_record',side_effect=OSError('simulated write failure')):
            with self.assertRaises(OSError):s.prepare(self.root,'R','PREPFAIL',TASK)
        self.assertFalse((self.root/'output/.synthesize-PREPFAIL').exists())
        self.assertFalse(list((self.root/'output').glob('.prepare-*')))


    def test_unsupported_heading_variants_rejected(self):
        for line in ('  ##### 虚构第五级', '    ## 隐藏标题', '\t### 隐藏标题', '##\t隐藏标题', '===', '---', '> 引用块'):
            with self.subTest(line=line):
                self.invalid(lambda c,md:(c,self.replace_first_block(md,lambda b:b+'\n'+line)))
        self.invalid(lambda c,md:(c,md.replace('# 测试材料','# 测试材料 #')))
        self.invalid(lambda c,md:(c,'  '+md))

    def test_an_institution_followed_by_a_year_of_data_is_not_a_manual_citation(self):
        from research_core.document.syntax import reject_manual_citations
        for text in ('收入增长（迪拜数据与统计机构，2026 年上半年）。', '收入增长（迪拜数据与统计机构，2026年上半年）。'):
            with self.subTest(text=text):
                reject_manual_citations(text, 'P001')

    def test_manual_citations_rejected_in_body_and_heading(self):
        for text in ('（虚构机构, 2026）[999]', '(Smith, 2026a)', '（机构, n.d.）', '[55–67]', '［1，2］'):
            with self.subTest(text=text):
                self.invalid(lambda c,md:(c,self.replace_first_block(md,lambda b:b+text)))
        self.invalid(lambda c,md:(c,md.replace('# 测试材料','# 测试材料[999]')))
        md=self.replace_first_block(self.md,lambda b:b.replace('增长6.5%','增长6.5%（2026年）',1))
        c=copy.deepcopy(self.c)
        c['units'][0]['statement']=c['units'][0]['statement'].replace('增长6.5%','增长6.5%（2026年）',1)
        validate(c,md,self.es,TASK)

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
        self.assertEqual(h.count('id="note-back-1"'),1)
        self.assertTrue(all(n==1 for n in collections.Counter(re.findall(r'\bid="([^"]+)"',h)).values()))
        self.assertEqual(len(p['citation_groups']),len(list(s.GROUP.finditer(md))))

    def test_bold_preserves_original_citations_and_notes(self):
        c=copy.deepcopy(self.c); c['notes']=[{'id':'N002','text':'测试附注'}]
        md=self.replace_first_block(self.md,lambda b:'**'+b+'[!N002]**')
        validate(c,md,self.es,TASK)
        _,h,p=render(c,md,self.es,TASK,self.snap)
        self.assertIn('<strong>',h)
        self.assertIn('</sup></strong>',h)
        self.assertEqual(h.count('id="note-back-1"'),1)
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


class OmissionAndAttribution(unittest.TestCase):
    """Regressions for the round-1 evaluation: hidden core omissions and unnamed institutions."""
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory()
        cls.root=project(Path(cls.tmp.name)/'normal'); retrieval(cls.root,'R')
        cls.snap,cls.es=s.upstream(cls.root,'R'); cls.c,cls.md=candidate(cls.es)

    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()

    def forecast_paragraph_removed(self):
        """The model omits the forecast paragraph and calls those atoms unimportant."""
        c=copy.deepcopy(self.c)
        removed=set(c['paragraphs'].pop(0)['unit_ids'])
        omitted={eid for u in c['units'] if u['id'] in removed for eid in u['evidence_ids']}
        c['units']=[u for u in c['units'] if u['id'] not in removed]
        for eid in omitted:
            c['dispositions'][eid]={'status':'omitted','important':False,'reason':'应纳入：直接回应增长前景'}
        for ref in c['references']: ref['evidence_ids']=[e for e in ref['evidence_ids'] if e not in omitted]
        c['references']=[ref for ref in c['references'] if ref['evidence_ids']]
        body=self.md.split('<!-- P002 -->')[1].strip()
        c['abstract']=body
        return c,'# 测试材料\n\n<!-- P002 -->\n'+body+'\n',omitted

    def test_selected_direct_forecast_cannot_be_an_unimportant_omission(self):
        c,md,omitted=self.forecast_paragraph_removed()
        self.assertTrue(all(s.required_importance(self.es[eid]) for eid in omitted))
        with self.assertRaisesRegex(ValueError,'selected direct forecast must be important'):
            validate(c,md,self.es,TASK)

    def test_important_omission_must_be_disclosed_exactly(self):
        c,md,omitted=self.forecast_paragraph_removed()
        for eid in omitted: c['dispositions'][eid]['important']=True
        with self.assertRaisesRegex(ValueError,'disclose exactly the current important omissions'):
            validate(c,md,self.es,TASK)
        c['limitations'],c['review']=s.current_disclosures(c['limitations'],c,self.es,True)
        stats=validate(c,md,self.es,TASK)
        # The audit counts the omitted forecasts in its denominator.
        self.assertLess(stats['important_inclusion_rate'],1)
        stale=s.omission_notice(self.es[next(iter(set(self.es)-omitted))],'已不再遗漏',True)
        with self.assertRaisesRegex(ValueError,'disclose exactly'):
            validate(dict(c,limitations=[*c['limitations'],stale]),md,self.es,TASK)

    def test_compile_records_required_importance_and_disclosure(self):
        explanation=[eid for eid,e in self.es.items() if not s.required_importance(e)]
        draft=dict(title='动力',blocks=[dict(kind='paragraph',claims=[
            dict(text=self.es[eid]['quote'],evidence_ids=[eid]) for eid in explanation])],
            abstract=[dict(text=self.es[explanation[0]]['quote'],evidence_ids=[explanation[0]])],
            important_evidence=[],omissions={eid:'范围外' for eid in self.es if eid not in explanation},limitations=[])
        compiled,_=s.compile_draft(draft,self.es,TASK,self.c['review'])
        forecasts=set(self.es)-set(explanation)
        self.assertTrue(all(compiled['dispositions'][eid]['important'] for eid in forecasts))
        self.assertEqual(sorted(compiled['limitations']),sorted(
            s.omission_notice(self.es[eid],'范围外',True) for eid in forecasts))

    def test_body_claim_cites_atoms_of_its_quote_whose_value_it_states(self):
        es=copy.deepcopy(self.es)
        first=next(eid for eid,e in es.items() if e['value_literal'])
        stated=dict(es[first],id='E'+'f'*24,value='9.9',value_literal='9.9%')
        unstated=dict(es[first],id='E'+'e'*24,value='8.8',value_literal='8.8%')
        es[stated['id']]=stated; es[unstated['id']]=unstated
        text=es[first]['quote'].rstrip('。')+'，另一数值为9.9%'
        draft=dict(title='比较',blocks=[dict(kind='paragraph',claims=[dict(text=text,evidence_ids=[first])])],
            abstract=[dict(text=text,evidence_ids=[first])],important_evidence=[first],
            omissions={eid:'范围外' for eid in es if eid not in (first,stated['id'])},limitations=[])
        compiled,_=s.compile_draft(draft,es,TASK,self.c['review'])
        self.assertEqual(compiled['units'][0]['evidence_ids'],[first,stated['id']])
        self.assertEqual(compiled['dispositions'][stated['id']]['status'],'included')
        self.assertEqual(compiled['dispositions'][unstated['id']]['status'],'omitted')

    def test_sibling_citation_needs_the_complete_value_and_its_period(self):
        es=copy.deepcopy(self.es)
        base=next(e for e in es.values() if e['value_literal'])
        quote='机构A预计2031年整体通胀15%、核心通胀15%、非石油增长8%与工业增长5%，2032年整体通胀15%。'
        rows=dict(a=('整体通胀','15','2031'),b=('核心通胀','15','2031'),c=('非石油增长','8','2031'),
                  d=('工业增长','5','2031'),e=('整体通胀','15','2032'))
        for char,(indicator,value,period) in rows.items():
            es['E'+char*24]=dict(base,id='E'+char*24,quote=quote,indicator=indicator,value=value,
                                 value_literal=value+'%',reference_period=period)
        text='机构A预计2031年整体通胀15%，非石油增长8%'
        claim=dict(text=text,evidence_ids=['E'+'a'*24])
        s.cite_quoted_values(claim,text,es)
        # c: another measure whose value occurs once in the quote; b: 15% is ambiguous between measures;
        # d: 5% is only a substring of 15%; e: the claim does not state 2032.
        self.assertEqual(claim['evidence_ids'],['E'+'a'*24,'E'+'c'*24])
        # Another quote's cited 2.0% already supplies that value; inflation 2.0% is not stated.
        two='机构A预计2025年GDP增长4.0%，通胀2.0%。'
        for char,(quote,indicator,value,period) in dict(g=(two,'GDP','4.0','2025'),i=(two,'通胀','2.0','2025'),
                h=('机构A预计2026年GDP增长2.0%。','GDP','2.0','2026')).items():
            es['E'+char*24]=dict(base,id='E'+char*24,quote=quote,indicator=indicator,value=value,
                                 value_literal=value+'%',reference_period=period)
        text='机构A预计2025年GDP增长4.0%，2026年放缓至2.0%'
        claim=dict(text=text,evidence_ids=['E'+'g'*24,'E'+'h'*24])
        s.cite_quoted_values(claim,text,es)
        self.assertEqual(claim['evidence_ids'],['E'+'g'*24,'E'+'h'*24])

    def test_table_header_names_the_institutions_of_its_rows(self):
        draft=model_draft(self.c,self.md)
        ids=[eid for claim in draft['blocks'][0]['claims'] for eid in claim['evidence_ids']]
        def table(headers):
            return dict(draft,blocks=[dict(kind='table',headers=headers,
                rows=[dict(cells=['2026年石油GDP增长','6.5%','7.2%'],evidence_ids=ids)]),*draft['blocks'][1:]])
        for headers,attribution in ((['指标','机构A','机构B'],' 6.5% 7.2%'),(['指标','甲','乙'],' 6.5%（机构A） 7.2%（机构B）')):
            c,md=s.compile_draft(table(headers),self.es,TASK,self.c['review'])
            c['references']=self.c['references']
            validate(c,md,self.es,TASK)
            # A header that names the institutions needs no program attribution; otherwise each value cell carries it.
            self.assertEqual(c['units'][0]['statement'],'2026年石油GDP增长'+attribution)

    def test_program_attributes_institutions_a_claim_leaves_unnamed(self):
        draft=model_draft(self.c,self.md)
        claims=draft['blocks'][0]['claims']
        claims[0]['text']=claims[0]['text'].replace('机构A','一家机构')
        claims[1]['text']='各机构预计2026年石油GDP增长6.5%与7.2%。'
        claims[1]['evidence_ids']=[*claims[0]['evidence_ids'],*claims[1]['evidence_ids']]
        claims.pop(0)
        c,md=s.compile_draft(draft,self.es,TASK,self.c['review'])
        c['references']=self.c['references']
        validate(c,md,self.es,TASK)
        self.assertEqual(c['units'][0]['statement'],'各机构预计2026年石油GDP增长6.5%（机构A）与7.2%（机构B）')

    def test_short_name_used_by_the_quote_names_the_institution(self):
        self.assertTrue(s.names_institution('惠誉预计迪拜经济收缩近5%','惠誉评级','惠誉预计2026年迪拜经济收缩近5%。'))
        # 世界 only occurs inside the full name 世界银行, so it is not a short form of that institution.
        self.assertFalse(s.names_institution('世界经济放缓','世界银行','世界银行预计2026年收缩1.6%。'))
        # A quote that writes the full name has no short form, even if a generic word shares its prefix.
        self.assertFalse(s.names_institution('世界经济增长2.6%','世界银行','世界银行预计2026年世界经济增长2.6%。'))
        self.assertFalse(s.names_institution('国际油价上涨','国际货币基金组织','国际油价上涨，但国际货币基金组织预计增长。'))
        # Without the full name, only a Chinese prefix used as a designation (followed by a reporting verb) counts.
        self.assertFalse(s.names_institution('世界经济增长2.6%','世界银行','世界经济增长2.6%，低于上年。'))
        # A country name that prefixes the institution is not its designation (the bank is 该行 here).
        self.assertFalse(s.names_institution('阿联酋2025年经济增长4.5%','阿联酋中央银行','该行预计阿联酋2025年经济增长4.5%。'))
        self.assertFalse(s.names_institution('Growth slows in 2026','International Monetary Fund',
                                             'IMF expects growth to slow in 2026.'))
        self.assertTrue(s.names_institution('IMF expects slower growth','International Monetary Fund (IMF)',
                                            'IMF expects growth to slow in 2026.'))
        self.assertFalse(s.names_institution('惠誉预计迪拜经济收缩近5%','惠誉评级','惠誉评级预计收缩近5%。'))

    def test_claim_must_name_each_cited_institution(self):
        c=copy.deepcopy(self.c); md=self.md
        for name in ('机构A','机构B'):
            md=md.replace(name+'预计','一家机构预计')
            for unit in c['units']: unit['statement']=unit['statement'].replace(name+'预计','一家机构预计')
        with self.assertRaisesRegex(ValueError,'name the original institution'):
            validate(c,md,self.es,TASK)

    def test_institution_name_or_bracketed_alias_is_accepted(self):
        self.assertTrue(s.names_institution('IMF预计2026年收缩3.9%','国际货币基金组织（IMF）'))
        self.assertTrue(s.names_institution('国际货币基金组织预计收缩','国际货币基金组织（IMF）'))
        self.assertTrue(s.names_institution('emirates nbd 假设油价回落','Emirates NBD'))
        self.assertFalse(s.names_institution('另有预测认为油价维持高位','ICAEW'))
        # A record attributed to several institutions names each of them.
        self.assertTrue(s.names_institution('IMF与世界银行均预计2027年反弹','IMF、世界银行'))
        self.assertFalse(s.names_institution('IMF预计2027年反弹','IMF、世界银行'))



class Readability(unittest.TestCase):
    def test_discarded_diagnostic_locates_a_split_prose_block_after_a_heading(self):
        from research_app.stages.synthesis import draft
        from research_core.document.review import reader_terms, without_review_locations

        source = dict(title="综合", blocks=[
            dict(kind="heading", level=2, text="经济增长"),
            dict(kind="paragraph", claims=[
                dict(text="原文讨论增长变化" * 28, evidence_ids=[]),
                dict(text="研究说明了经济前景" * 28, evidence_ids=["E" + "a" * 24]),
            ]),
        ])
        self.assertEqual(s.paragraph_blocks(source, TASK), [1, 1])
        with self.assertRaisesRegex(ValueError, r"block:1: unknown claim evidence") as caught:
            s.compile_body(source, {}, TASK)
        detail = str(caught.exception)[:300]
        located = draft.locate_defect(caught.exception, source, TASK).diagnostic(300)
        self.assertEqual(without_review_locations(located), detail)
        self.assertIn("第1、2段：论断引用了本次选证范围外的证据", reader_terms(located))
        self.assertIn("正文块 2：论断引用了本次选证范围外的证据", reader_terms(detail))

    """Regressions for batch C: reader-facing structure, attribution placement and clean exports."""
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory()
        cls.root=project(Path(cls.tmp.name)/'normal'); retrieval(cls.root,'R')
        cls.snap,cls.es=s.upstream(cls.root,'R'); cls.c,cls.md=candidate(cls.es)
        cls.ids=list(cls.es)  # A 6.5%, A view, B 7.2%, B view

    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()

    def compile(self, blocks, abstract=None, limitations=()):
        draft=dict(title='测试材料',blocks=blocks,abstract=abstract or [dict(text='机构A预计2026年石油GDP增长6.5%',evidence_ids=[self.ids[0]])],
                   important_evidence=[],omissions={},limitations=list(limitations))
        body,markdown,used=s.compile_body(copy.deepcopy(draft),self.es,TASK)
        draft['omissions']={eid:'范围外' for eid in self.es if eid not in used}
        c,md=s.compile_draft(draft,self.es,TASK,self.c['review'])
        c['references']=[{**r,'evidence_ids':[e for e in r['evidence_ids'] if e in used]} for r in self.c['references']]
        c['references']=[r for r in c['references'] if r['evidence_ids']]
        return draft,c,md

    def test_unnamed_institution_is_named_beside_its_value_not_at_sentence_end(self):
        a,_,b,_=self.ids
        text='一家机构预计2026年石油GDP增长6.5%，另一家机构预计7.2%，两者均高于上年'
        _,c,_=self.compile([dict(kind='paragraph',claims=[dict(text=text,evidence_ids=[a,b])])])
        self.assertEqual(c['units'][0]['statement'],'一家机构预计2026年石油GDP增长6.5%（机构A），另一家机构预计7.2%（机构B），两者均高于上年')

    def test_attribution_follows_a_per_unit_suffix_of_the_value(self):
        row=dict(self.es[self.ids[0]],value_literal='190万桶',unit='万桶/日')
        self.assertEqual(s.attributed('石油日产量为190万桶/日（产量）',{'机构A':[row]},True),'石油日产量为190万桶/日（机构A）（产量）')

    def test_attribution_follows_a_percent_suffix_outside_the_literal(self):
        row=dict(self.es[self.ids[0]],value_literal='25.0')
        self.assertEqual(s.attributed('财政收入占GDP的25.0%',{'机构A':[row]},True),
                         '财政收入占GDP的25.0%（机构A）')

    def test_markdown_escapes_source_metadata_and_external_text(self):
        a=self.ids[0]
        row=dict(cells=['预测',self.es[a]['quote']],evidence_ids=[a])
        _,c,md=self.compile([dict(kind='table',headers=['类别','内容'],rows=[row])],
                            limitations=['口径以<b>原表</b>为准 | 未换算。'])
        # An authorless report's title becomes the citation author inside a table cell.
        c['references']=[dict(r,author=None,title='Trade | Outlook <b>') for r in c['references']]
        m,h,_=render(c,md,self.es,TASK,self.snap)
        unescaped_pipe=re.compile(r'(?<!\\)\|')
        line=next(l for l in m.splitlines() if l.startswith('| 预测'))
        self.assertEqual(len(unescaped_pipe.findall(line)),3,line)
        self.assertIn(r'Trade \| Outlook \<b\>',line)
        self.assertNotRegex(m,r'(?<!\\)<b>')
        self.assertIn(r'- 口径以\<b\>原表\</b\>为准 \| 未换算。',m)
        self.assertIn(r'*Trade \| Outlook \<b\>*',m)
        # HTML keeps entity escaping, and the JSON label keeps the literal title.
        self.assertIn('Trade | Outlook &lt;b&gt;',h)
        self.assertNotIn('<b>',h)

    def test_count_evidence_is_not_attributed_beside_a_percentage(self):
        # A "5 家" count shares the literal 5 with another institution's 5% forecast; the % suffix is not its unit.
        count=dict(value_literal='5',unit='家',quote='机构A统计有5家银行参与',reference_period='2026年')
        forecast=dict(value_literal='5%',unit='%',quote='机构B预计2026年增长5%',reference_period='2026年')
        self.assertEqual(s.attributed('2026年经济增长5%',{'机构A':[count],'机构B':[forecast]},True),
                         '2026年经济增长5%（机构B）（所引资料：机构A）')
        # A compatible unit, or none recorded, still places the name after the suffix.
        self.assertEqual(s.attributed('2026年经济增长5%',{'机构A':[dict(count,unit='%')]},True),'2026年经济增长5%（机构A）')
        self.assertEqual(s.attributed('2026年经济增长5%',{'机构A':[dict(count,unit='unknown')]},True),'2026年经济增长5%（机构A）')
        self.assertEqual(s.attributed('日产量为190万桶/日',{'机构A':[dict(count,value_literal='190万桶',unit='万桶/日')]},True),
                         '日产量为190万桶/日（机构A）')

    def test_unstated_forecast_does_not_inherit_a_clause_with_shared_wording(self):
        row=dict(self.es[self.ids[0]],value_literal='0.5%',quote='2026年阿联酋经济将增长0.5%')
        self.assertEqual(s.attributed('2026年阿联酋经济将出现明显收缩',{'机构A':[row]},True),
                         '2026年阿联酋经济将出现明显收缩（所引资料：机构A）')

    def test_repeated_value_is_attributed_by_its_reference_year_or_left_to_the_citation(self):
        def row(name,year): return dict(value_literal='3%',reference_period=year,quote=f'{name}预计{year}增长3%')
        targets={'机构A':[row('机构A','2026年')],'机构B':[row('机构B','2027年')]}
        self.assertEqual(s.attributed('一家机构预计2026年增长3%，另一家机构预计2027年增长3%',targets,True),
                         '一家机构预计2026年增长3%（机构A），另一家机构预计2027年增长3%（机构B）')
        # Neither clause names a year: guessing would credit one forecast to both institutions.
        self.assertEqual(s.attributed('两家机构分别预计增长3%和3%',targets,True),
                         '两家机构分别预计增长3%和3%（所引资料：机构A、机构B）')

    def test_sibling_atom_is_cited_only_when_the_statement_states_its_period_place_and_unit(self):
        quote='机构A数据显示，1月和2月CPI同比均为3%，迪拜为3%，Q1和Q2均增长3%，上半年和下半年均为3%，另有3家银行'
        base=dict(source='S',location='L',quote_start=0,quote=quote,original_institution='机构A',indicator='CPI同比',
                  value_literal='3%',unit='%',geography='阿联酋')
        cited=dict(base,reference_period='2026年1月')
        siblings={
            'feb':dict(base,reference_period='2026年2月'),
            'dubai':dict(base,reference_period='2026年1月',geography='迪拜'),
            'q2':dict(base,reference_period='2026年第二季度'),
            'h2':dict(base,reference_period='2026年下半年'),
            'count':dict(base,reference_period='2026年1月',value_literal='3',unit='家'),
        }
        cases=[
            ('2026年1月CPI同比为3%',[]),                      # reviewer: February's 3% is not stated
            ('2026年1月和2月CPI同比均为3%',['feb']),
            ('2026年一月、二月CPI同比均为3%',['feb']),
            ('2026年1月阿联酋CPI同比为3%，迪拜亦为3%',['dubai']),
            ('2026年1月CPI同比为3%，第二季度亦为3%',['q2']),
            ('2026年1月CPI同比为3%，下半年亦为3%',['h2']),
        ]
        for statement,expected in cases:
            with self.subTest(statement=statement):
                evidence={'cited':cited,**siblings}
                claim=dict(evidence_ids=['cited'])
                s.cite_quoted_values(claim,statement,evidence)
                self.assertEqual(claim['evidence_ids'],['cited',*expected])

    def test_value_is_attributed_only_where_no_other_period_is_named(self):
        def row(year): return dict(value_literal='3%',unit='%',reference_period=year,quote=f'预计{year}增长3%')
        cases=[
            # reviewer: the only 3% belongs to the 2026 forecast, not to B's 2027 one
            ('2026年增长3%',{'机构A':[row('2026年')],'机构B':[row('2027年')]},'2026年增长3%（机构A）（所引资料：机构B）'),
            ('2026年增长3%',{'机构B':[row('2027年')]},'2026年增长3%（所引资料：机构B）'),
            ('2026年第一季度增长3%',{'机构B':[row('2026年第二季度')]},'2026年第一季度增长3%（所引资料：机构B）'),
            ('2026年1月通胀为3%',{'机构B':[row('2026年2月')]},'2026年1月通胀为3%（所引资料：机构B）'),
            ('上半年增长3%',{'机构B':[row('2026年下半年')]},'上半年增长3%（所引资料：机构B）'),
            # no period named: the unique value is the row's
            ('经济增长3%',{'机构B':[row('2027年')]},'经济增长3%（机构B）'),
            # 2026亿元 is an amount, not a year
            ('规模达2026亿元，增长3%',{'机构B':[row('2027年')]},'规模达2026亿元，增长3%（机构B）'),
            # the clause names the row's own period even though the claim names another
            ('2026年增长2%，2027年增长3%',{'机构B':[row('2027年')]},'2026年增长2%，2027年增长3%（机构B）'),
        ]
        for text,targets,expected in cases:
            with self.subTest(text=text,targets=list(targets)):
                self.assertEqual(s.attributed(text,targets,True),expected)

    def test_attributed_judgment_stays_in_the_claim_and_author_narration_moves(self):
        institutions=[('机构A','机构A预计2026年石油GDP增长6.5%'),('IMF','IMF预计增长放缓')]
        lead='机构A预计2026年石油GDP增长6.5%'
        cases=[
            # reviewer: a cited institution's policy judgment is a finding, not method narration
            (lead+'；机构A认为两项预测口径不同，不宜直接比较',[]),
            (lead+'；该机构强调资料未说明增长来源',[]),
            ('IMF预计增长放缓；IMF认为该预测不宜作为加息依据',[]),
            ('Oil GDP grows 6.5%; the bank argues the figures cannot be compared',[]),
            (lead+'；两项预测口径不同，不宜合并为单一数值',['两项预测口径不同，不宜合并为单一数值']),
            (lead+'（本文未作平均）',['本文未作平均']),
        ]
        for text,moved in cases:
            with self.subTest(text=text):
                kept,actual=s.split_meta(text,institutions)
                self.assertEqual(actual,moved)
                if not moved:
                    self.assertEqual(kept,text)
        # The abstract renders the same claim and keeps the judgment too.
        claim=dict(text=lead+'；机构A认为两项预测口径不同，不宜直接比较',evidence_ids=[self.ids[0]])
        self.assertIn('机构A认为两项预测口径不同，不宜直接比较',s.render_claims([claim],self.es,True))

    def test_periods_share_one_grammar_for_claims_and_reference_periods(self):
        cases=[
            ('2026年二月',{('year',2026),('month',2)}),
            ('2026年2月',{('year',2026),('month',2)}),
            ('2026年十二月',{('year',2026),('month',12)}),
            ('February 2026',{('year',2026),('month',2)}),
            ('May 2026',{('year',2026),('month',5)}),
            ('growth may slow',set()),
            ('2026年第一季度',{('year',2026),('quarter',1)}),
            ('2026年3季度',{('year',2026),('quarter',3)}),
            ('2026Q4',{('year',2026),('quarter',4)}),
            ('2026年上半年',{('year',2026),('half',1)}),
            ('H2 2026',{('year',2026),('half',2)}),
            ('规模达2026亿元',set()),
            ('月度数据',set()),
            ('一个月内',set()),
        ]
        for text,expected in cases:
            with self.subTest(text=text):
                self.assertEqual(s.periods(text),expected)

    def test_chinese_month_in_a_reference_period_is_checked(self):
        # reviewer: 「2026年二月」 yielded only a year, so February matched a January claim
        quote='机构A数据显示，1月和2月CPI同比均为3%'
        base=dict(source='S',location='L',quote_start=0,quote=quote,original_institution='机构A',indicator='CPI同比',
                  value_literal='3%',unit='%',geography='阿联酋')
        evidence={'jan':dict(base,reference_period='2026年一月'),'feb':dict(base,reference_period='2026年二月')}
        for statement,expected in [('2026年一月CPI同比为3%',['jan']),('2026年1月CPI同比为3%',['jan']),
                                   ('2026年一月、二月CPI同比均为3%',['jan','feb'])]:
            with self.subTest(statement=statement):
                claim=dict(evidence_ids=['jan'])
                s.cite_quoted_values(claim,statement,evidence)
                self.assertEqual(claim['evidence_ids'],expected)
        feb=dict(value_literal='3%',unit='%',reference_period='2026年二月',quote='机构B称2月CPI为3%')
        self.assertEqual(s.attributed('2026年一月CPI同比为3%',{'机构B':[feb]},True),'2026年一月CPI同比为3%（所引资料：机构B）')
        self.assertEqual(s.attributed('2026年二月CPI同比为3%',{'机构B':[feb]},True),'2026年二月CPI同比为3%（机构B）')

    def test_reflow_breaks_only_outside_inline_spans(self):
        a=self.ids[0]
        bold='**'+'石油产量回升'*40+'。'+'替代出口通道提供支持'*20+'**'
        cases=[
            ('bold across a sentence end',bold+'。'+'非石油部门稳步扩张'*20+'。'),
            ('bold then citation','前文'+'。'+bold+'['+a+']。'+'非石油部门稳步扩张'*30+'。'),
        ]
        for label,text in cases:
            with self.subTest(label):
                parts=s.prose_parts(text,True)
                self.assertEqual(''.join(parts),text)
                self.assertGreater(len(parts),1)
                for part in parts:
                    self.assertEqual(part.count('**')%2,0,part)
        # Claim groups and abstract paragraphs do not split a bold span written across claims.
        claims=[dict(text='**'+'石油产量回升'*45,evidence_ids=[a]),dict(text='替代出口通道提供支持'*20+'**',evidence_ids=[a]),
                dict(text='非石油部门稳步扩张'*45,evidence_ids=[a])]
        groups=s.balanced_groups(claims,'han_characters')
        self.assertEqual([len(g) for g in groups],[2,1])
        self.assertEqual(s.claim_breaks(claims),{2})

    def test_draft_structure_is_validated_before_lone_subheadings_are_dropped(self):
        a=self.ids[0]
        para=dict(kind='paragraph',claims=[dict(text=self.es[a]['quote'],evidence_ids=[a])])
        cases=[
            ('level 99 lone child',dict(kind='heading',level=99,text='子标题'),'invalid heading level'),
            ('lone child without text',dict(kind='heading',level=3),'heading'),
            ('lone child with blank text',dict(kind='heading',level=3,text='  '),'heading'),
            ('lone child with a string level',dict(kind='heading',level='3',text='子标题'),'invalid heading level'),
        ]
        for label,child,message in cases:
            with self.subTest(label):
                blocks=[dict(kind='heading',level=2,text='石油增长'),child,copy.deepcopy(para)]
                with self.assertRaisesRegex(ValueError,'block:1: .*'+message):
                    self.compile(blocks)

    def test_unnamed_institution_is_named_after_the_clause_restating_its_quote(self):
        a_view=self.ids[1]
        text='该机构认为石油增产是增长动力，但机构B另有判断'
        _,c,_=self.compile([dict(kind='paragraph',claims=[dict(text=text,evidence_ids=[a_view])])])
        self.assertEqual(c['units'][0]['statement'],'该机构认为石油增产是增长动力（机构A），但机构B另有判断')

    def test_unlocatable_institution_is_marked_as_cited_material_not_as_author(self):
        a_view=self.ids[1]
        text='机构B强调需求端风险'
        _,c,md=self.compile([dict(kind='paragraph',claims=[dict(text=text,evidence_ids=[a_view])])])
        self.assertEqual(c['units'][0]['statement'],'机构B强调需求端风险（所引资料：机构A）')
        self.assertTrue(s.names_institution(c['units'][0]['statement'],'机构A'))

    def test_method_narration_moves_to_the_claim_note_without_changing_the_draft(self):
        a,_,b,_=self.ids
        text='机构A预计2026年石油GDP增长6.5%（按正文归属为机构A而非机构B）；机构B预计7.2%；两项预测口径不同，不宜合并为单一数值'
        blocks=[dict(kind='paragraph',claims=[dict(text=text,evidence_ids=[a,b])])]
        draft,c,md=self.compile(blocks)
        self.assertEqual(c['units'][0]['statement'],'机构A预计2026年石油GDP增长6.5%；机构B预计7.2%')
        self.assertEqual(c['notes'],[dict(id='N001',text='按正文归属为机构A而非机构B；两项预测口径不同，不宜合并为单一数值')])
        self.assertEqual(draft['blocks'][0]['claims'][0]['text'],text)
        self.assertNotIn('note',draft['blocks'][0]['claims'][0])
        self.assertEqual(s.compile_draft(draft,self.es,TASK,self.c['review'])[1],md)

    def test_method_narration_with_a_number_stays_in_the_body(self):
        a=self.ids[0]
        text='机构A预计2026年石油GDP增长6.5%；该6.5%不宜与月度数据合并'
        _,c,_=self.compile([dict(kind='paragraph',claims=[dict(text=text,evidence_ids=[a])])])
        self.assertEqual(c['units'][0]['statement'],text)
        self.assertEqual(c['notes'],[])

    def test_overlong_paragraph_is_split_at_claim_boundaries_with_its_note_last(self):
        a,a_view,b,b_view=self.ids
        filler='，'+'石油部门产出恢复'*25
        claims=[dict(text='机构A预计2026年石油GDP增长6.5%'+filler,evidence_ids=[a]),
                dict(text='机构A认为石油增产是增长动力'+filler,evidence_ids=[a_view]),
                dict(text='机构B预计2026年石油GDP增长7.2%'+filler,evidence_ids=[b])]
        _,c,md=self.compile([dict(kind='paragraph',claims=claims,note='整段口径说明')])
        doc=s.parse_document(md,zh=True)
        self.assertGreater(len(c['paragraphs']),1)
        self.assertEqual([u for p in c['paragraphs'] for u in p['unit_ids']],['S001','S002','S003'])
        self.assertTrue(all(s.count_length('\n'.join(b['lines']),'han_characters')<=s.PARAGRAPH_LIMIT['han_characters']
                            for b in doc['blocks'].values()))
        self.assertIn('[!N001]',doc['blocks'][c['paragraphs'][-1]['id']]['lines'][-1])

    def test_lone_subheading_is_dropped_into_its_parent_section(self):
        a,a_view,b,b_view=self.ids
        para=lambda eid:dict(kind='paragraph',claims=[dict(text=self.es[eid]['quote'],evidence_ids=[eid])])
        blocks=[dict(kind='heading',level=2,text='石油增长'),dict(kind='heading',level=3,text='石油增长的来源'),para(a),para(a_view),
                dict(kind='heading',level=2,text='机构分歧'),para(b),dict(kind='heading',level=3,text='机构B预测'),para(b_view),
                dict(kind='heading',level=3,text='机构B观点'),para(b)]
        _,c,md=self.compile(blocks)
        titles=[n['title'] for n in s.parse_document(md,zh=True)['tree']]
        self.assertEqual(titles,['测试材料','一、石油增长','二、机构分歧','（一）机构B预测','（二）机构B观点'])

    def test_abstract_has_one_paragraph_per_body_section_without_a_length_gate(self):
        a,a_view,b,b_view=self.ids
        para=lambda eid:dict(kind='paragraph',claims=[dict(text=self.es[eid]['quote'],evidence_ids=[eid])])
        blocks=[dict(kind='heading',level=2,text='机构A'),para(a),para(a_view),dict(kind='heading',level=2,text='机构B'),para(b),para(b_view)]
        abstract=[dict(text=self.es[eid]['quote'],evidence_ids=[eid]) for eid in (a,a_view,b)]
        _,c,md=self.compile(blocks,abstract)
        self.assertEqual(len(c['abstract'].split('\n\n')),2)
        validate(c,md,self.es,TASK)
        long=dict(text='机构A预计2026年石油GDP增长6.5%'+'，石油部门产出恢复'*130,evidence_ids=[a])
        s.validate_abstract(s.render_claims([long],self.es,True),{a},self.es)

    def test_publication_reflows_long_prose_without_moving_citations(self):
        a = self.ids[0]
        citation = '[' + a + ']'
        text = '石油产量回升' * 45 + '。' + '替代出口通道提供支持' * 25 + citation + '。'
        parts = s.prose_parts(text, True)
        self.assertEqual(len(parts), 2)
        self.assertEqual(''.join(parts), text)
        self.assertNotIn(citation, parts[0])
        self.assertTrue(parts[1].endswith(citation + '。'))

    def test_publication_never_breaks_a_sentence_at_a_clause_mark(self):
        for zh, text in [(True, '石油产量回升' * 45 + '；' + '替代出口通道提供支持' * 25 + '，非石油部门扩张' * 5 + '。'),
                         (False, 'oil output recovers; ' * 90 + 'non-oil sectors expand, ' * 30 + 'as planned.')]:
            with self.subTest(zh=zh):
                self.assertEqual(s.prose_parts(text, zh), [text])

    def test_display_credits_actual_growth_to_the_source_named_in_the_chart(self):
        report, chart = self.ids[:2]
        common_row = dict(source='同一材料', geography='某地', reference_period='2026年上半年')
        evidence = {
            report: dict(common_row, quote='| 建筑业 | 2.4% | 332 |', original_institution='报告机构',
                         indicator='实际增速', value_literal='2.4%', relation_anchors=[{'quote': '报告机构：'}]),
            chart: dict(common_row, quote='| 建筑业 | +2.4% |', original_institution='统计机构',
                        location='word/document.xml/image 2/word/media/image2.png/chars 1-231',
                        indicator='实际增长率同比变化', value_literal='+2.4%',
                        relation_anchors=[{'quote': '同比增长率。数据来源：统计机构。'}]),
        }
        text = f'报告机构数据显示，建筑业增加值332亿元，实际增长2.4%（报告机构）[{report}]。'
        expected = f'报告机构列示，建筑业增加值332亿元，实际增长2.4%（报告机构引用统计机构数据，见图片2）[{report}]。'
        self.assertEqual(s.show_data_credits(text, evidence, s.credited_growth_series(evidence)), expected)
        evidence[report].update(quote='建筑业实际增加值同比增长2.4%。', indicator='unknown')
        self.assertEqual(s.show_data_credits(text, evidence, s.credited_growth_series(evidence)), expected)
        evidence[chart]['reference_period'] = '2025年上半年'
        self.assertEqual(s.show_data_credits(text, evidence, s.credited_growth_series(evidence)), text)

    def test_markdown_is_clean_and_html_keeps_links(self):
        a,a_view,b,b_view=self.ids
        para=lambda eid,note=None:dict(kind='paragraph',claims=[dict(text=self.es[eid]['quote'],evidence_ids=[eid],**({'note':note} if note else {}))])
        review_note=(s.REVIEW_PREFIX+'第2段把"claim"与peer_sections重复陈述，见'+a+'。应按第3节的做法统一。')
        blocks=[dict(kind='heading',level=2,text='机构A'),para(a,'引自“机构A”报告'),para(a_view),dict(kind='heading',level=2,text='机构B'),para(b),para(b_view)]
        _,c,md=self.compile(blocks,limitations=['各机构口径不同，不宜直接比较。','信贷月度数据未标明年份。',review_note])
        validate(c,md,self.es,TASK)
        m,h,p=render(c,md,self.es,TASK,self.snap)
        self.assertNotRegex(m,r'<[A-Za-z!/][^>]*>|&(?:quot|amp|lt|gt|#\d+);')
        self.assertIn('# 测试材料\n',m);self.assertNotIn('[注',m.split('\n',1)[0]);self.assertNotIn('<sup',h.split('</h1>')[0])
        self.assertIn('机构A预计2026年石油GDP增长6.5%（机构A，第1行）〔注1〕',m)
        self.assertIn('1. 引自“机构A”报告',m)
        self.assertIn('<a href="#ref-1">机构A，第1行</a>',h);self.assertIn('id="note-1"',h)
        groups={g['topic']:g['items'] for g in p['limitations']}
        self.assertEqual(groups['口径与可比性'],['各机构口径不同，不宜直接比较。'])
        self.assertEqual(groups['时间与期间'],['信贷月度数据未标明年份。'])
        # Reviewer findings keep the defect, lose the repair instruction, contract terms and evidence IDs.
        finding=groups['AI 复核未决意见（研究者确认交付时已知）'][0]
        self.assertEqual(finding,'第2段把"claim"与同主题段落重复陈述，见机构A第1行。')
        self.assertNotRegex(m,s.EID)
        self.assertIn('综合过程说明\n\n- ',m)

    def test_review_finding_drops_trailing_repair_clause(self):
        # DeepSeek round-2 wording: the repair instruction is a trailing clause, not its own sentence.
        finding = ('同一数据在两节中一处直接归属阿联酋、一处标为归属不确定，属实质性口径矛盾，'
                   '应统一为“惠誉该段落未明确标注地理口径，应谨慎”的谨慎表述。')
        self.assertEqual(s.finding_text(finding), '同一数据在两节中一处直接归属阿联酋、一处标为归属不确定，属实质性口径矛盾。')
        finding = '来源描述不一致（正文句 vs 图片条目）；应统一来源表述，避免读者误判证据强度。另见第4段。'
        self.assertEqual(s.finding_text(finding), '来源描述不一致（正文句 vs 图片条目）。另见第4段。')
        # A quoted source clause that starts with a repair word is source text, not an instruction.
        quoted = '正文引用“产量恢复，应视油价而定”，但未给出年份。'
        self.assertEqual(s.finding_text(quoted), quoted)

    def test_evidence_id_run_becomes_its_distinct_positions(self):
        a,b,c='E'+'a'*24,'E'+'b'*24,'E'+'c'*24
        spots={a:'材料图片4',b:'材料图片4',c:'材料第42段'}
        text=f'见表格摘录（{a}、{b}、{c}）与{a}/{b}，另见{c}；{a}。'
        self.assertEqual(s.located(text,spots.get),'见表格摘录（材料图片4、材料第42段）与材料图片4，另见材料第42段；材料图片4。')

    def test_publication_preserves_note_ratings_and_non_review_terms(self):
        a = self.ids[0]
        rating = '穆迪评级为A1，B2级和P3是原文分类。'
        blocks = [dict(kind='paragraph', claims=[
            dict(text=self.es[a]['quote'], evidence_ids=[a], note=rating)])]
        _, candidate, markdown = self.compile(blocks, limitations=[rating])
        md, html, publication = render(candidate, markdown, self.es, TASK, self.snap)
        for text in (md, html):
            self.assertIn(rating, text)
        self.assertIn(rating, [n['text'] for n in publication['notes']])
        english = 'The section notes that the claims differ.'
        groups = s.limitation_groups([english, s.REVIEW_PREFIX + english], [], lambda _: '', False)
        self.assertEqual([group['items'] for group in groups], [[english], [english]])

    def test_lost_evidence_notice_is_hidden_once_the_body_includes_that_evidence(self):
        a, b = self.ids[0], self.ids[1]
        lost = ('The revision removed important evidence that the accepted body included. '
                f'Keep each item in the body with its attribution: {a}: 摘要; {b}: 摘要')
        notices = [s.REVIEW_PREFIX + 'section 0, block 0, claim 0：' + lost, '「经济增长」复核修订未通过程序校验，保留原稿：' + lost,
                   '其他说明']
        both = {a: dict(status="included"), b: dict(status="included")}
        self.assertEqual(s.without_resolved_losses(notices, both), ['其他说明'])
        partly = {a: dict(status="included"), b: dict(status="omitted")}
        self.assertEqual(s.without_resolved_losses(notices, partly), notices)

    def test_publication_localizes_retained_review_diagnostics(self):
        a, lost = self.ids[0], self.ids[1]  # the body cites `a`; `lost` is still missing, so its notice stays
        limitations = [
            s.REVIEW_PREFIX + 'section 0, block 0, claim 0：The revision removed important evidence '
            f'that the accepted body included. Keep each item in the body with its attribution: {lost}',
            '「经济增长」复核修订未通过程序校验，保留原稿：block:0: unknown claim evidence',
        ]
        blocks = [dict(kind='paragraph', claims=[dict(text=self.es[a]['quote'], evidence_ids=[a])])]
        _, candidate, markdown = self.compile(blocks, limitations=limitations)
        md, html, _ = render(candidate, markdown, self.es, TASK, self.snap)
        for output in (md, html):
            self.assertIn('分区 1 正文块 1 第1条论断', output)
            self.assertIn('论断引用了本次选证范围外的证据', output)
            for technical in ('block:0', 'unknown claim evidence', 'The revision removed', a, lost):
                self.assertNotIn(technical, output)


    def test_reviewer_section_numbers_read_from_one_on_every_display_surface(self):
        from research_core.document.review import limitation_groups, review_notice

        mixed = (s.REVIEW_PREFIX + "第0节标题重复；第0节第1段第1句与「第二组」（第1节第2段第1句）冲突；第3节第2段另有数据。")
        shown = review_notice(mixed)
        self.assertIn("第1节标题重复；第1节第1段第1句", shown)
        self.assertIn("「第二组」（第1节第2段第1句）", shown)  # program-written, already reader-numbered
        self.assertIn("第4节第2段", shown)
        self.assertNotIn("第0节", shown)
        self.assertIn("分区 2 正文块 2", review_notice("第2节第2块第1条：后续待核对"))  # explicit 1-based block form is untouched
        [group] = limitation_groups([mixed], [], lambda eid: eid, True)
        text = " ".join(group["items"])
        self.assertNotIn("第0节", text)
        self.assertIn("第1节第1段第1句", text)

    def test_saved_review_targets_follow_compiled_paragraphs_in_merged_sections(self):
        from research_app.stages.synthesis import collaboration, context, draft, review
        from research_core.document.review import review_notice, review_positions, without_review_locations, without_review_partition

        title = "共同主题"
        heading = dict(kind="heading", level=2, text=title)
        paragraphs = [dict(kind="paragraph", claims=[dict(text=self.es[eid]["quote"], evidence_ids=[eid])])
                      for eid in (self.ids[0], self.ids[2])]
        first = "section 0, block 1, claim 0：首段待核对"
        second = "第2节第2块第1条：后续分区待核对"
        unknown = "section 3, block 0, claim 0：位置待核对"
        sections = [dict(draft=dict(title=title, abstract=[], blocks=[heading, paragraph]),
                         candidate=dict(paragraphs=[dict(id="P001")], dispositions={
                             paragraph["claims"][0]["evidence_ids"][0]: dict(status="included", important=True)
                         })) for paragraph in paragraphs]
        revised = copy.deepcopy(sections[1]["draft"]["blocks"])
        revised[1]["claims"][0]["evidence_ids"] = ["E" + "a" * 24]
        books = {row["source"]: {"fields": {}} for row in self.es.values()}
        ctx = context.SynthesisContext(task=TASK, evidence=self.es, books=books, instructions="", payload={"scope": {}},
                                       generate=lambda *_args, **_kwargs: {}, root=self.root)
        with patch.object(review, "review_unit_groups", return_value=[[1]]), patch.object(
                collaboration, "run", return_value={"sections": [dict(index=1, title=title, blocks=revised)]}):
            retained, [rejected], _, _ = review.review_sections(ctx, sections)
        self.assertEqual(retained, sections)
        _, candidate, markdown = self.compile(
            [heading, *paragraphs], limitations=[s.REVIEW_PREFIX + note for note in (first, second, unknown)] + [rejected])
        run = "mapped-review"
        s.prepare(self.root, "R", run, TASK)
        final, work = core.run_paths(self.root, run, "synthesize")
        core.write_json(work / "candidate.json", candidate)
        (work / "candidate.md").write_text(markdown, encoding="utf-8")
        checkpoint = self.root / "checkpoints" / run / "large"
        checkpoint.mkdir(parents=True)
        for i, section in enumerate(sections):
            core.save_record(checkpoint / f"section-{i}.json", dict(result=section))
        core.save_record(checkpoint / "mapping.json", dict(
            section_paths=["section-0.json", "section-1.json"], section_hashes=[core.key(row) for row in sections],
            paragraphs={f"P{i+1:03}": dict(section=i, paragraph="P001") for i in range(2)},
            draft_hash=core.key(dict(candidate=candidate, markdown=markdown))))
        positions = review_positions(checkpoint, s.parse_document(markdown, zh=True), TASK)
        self.assertIn("第1节第1段第1句", review_notice(first, positions))
        self.assertIn("第1节第2段第1句", review_notice(second, positions))
        self.assertIn("分区 4 正文块 1", review_notice(unknown, positions))
        self.assertIn("分区 1 正文块 1", review_notice("section 0, block 0", positions))
        diagnosis = "论断引用了本次选证范围外的证据"
        self.assertIn(f"保留原稿：第1节第2段：{diagnosis}", review_notice(rejected, positions))
        self.assertIn(f"保留原稿：分区 2 正文块 2：{diagnosis}", review_notice(rejected))
        self.assertIn("block:1: unknown claim evidence", without_review_locations(rejected))
        self.assertIn(f"保留原稿：正文块 2：{diagnosis}", review_notice(without_review_partition(rejected), positions))
        prefix = rejected.partition("保留原稿：")[0] + "保留原稿："
        paragraph_error = draft.SynthesisDefect("unsupported numbers in cited sentence P001", paragraph_blocks=[1])
        self.assertIn("第1节第2段", review_notice(prefix + paragraph_error.diagnostic(200, section=1), positions))
        self.assertIn("修订位置待核对", review_notice(prefix + str(paragraph_error), positions))
        s.finish(self.root, run)
        for file in ("synthesis.md", "synthesis.html"):
            output = (final / file).read_text(encoding="utf-8")
            self.assertIn("第1节第1段第1句", output)
            self.assertIn("第1节第2段第1句", output)
            self.assertIn("分区 4 正文块 1", output)
            self.assertIn(f"保留原稿：第1节第2段：{diagnosis}", output)
            self.assertNotIn("section 0, block 1", output)

    def test_substantive_negative_conclusion_stays_in_body_and_abstract(self):
        a = self.ids[0]
        conclusion = '机构A认为油价回落不应视为财政风险上升'
        claim = dict(text=self.es[a]['quote'].rstrip('。') + '；' + conclusion, evidence_ids=[a])
        _, candidate, _ = self.compile([dict(kind='paragraph', claims=[claim])], [claim])
        self.assertIn(conclusion, candidate['units'][0]['statement'])
        self.assertIn(conclusion, candidate['abstract'])

    def test_reader_locations_cover_every_parser_format(self):
        from research_core.common import reader_location
        cases={'word/document.xml/body/64':'第64段','word/document.xml/body/19/row 3':'第19段表格第3行',
               'word/document.xml/image 4/word/media/image4.png/chars 10-20':'图片4','word/footnotes.xml/id 2/1':'脚注2',
               'word/header1.xml/1':'页眉','page 3/block 7':'第3页','line 5':'第5行','lines 5-7':'第5–7行',
               'web/00012/paragraph':'网页第12段','HTML block 4 (p)':'网页第4段','Sheet1!A5:F5':'工作表「Sheet1」第5行'}
        for location,label in cases.items():
            with self.subTest(location=location):
                self.assertEqual(reader_location(location),label)
        self.assertEqual(reader_location('word/document.xml/body/64',False),'para. 64')
        self.assertEqual(reader_location('custom/位置'),'custom/位置')


if __name__=='__main__':
    unittest.main(verbosity=2)
