"""Regression probes for the v0.1.4 audit and final re-review. No network/model calls."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_synthesize import project, retrieval, candidate, validate, s, TASK
import common
import ingest
import retrieve as r
import validate as v


class FinalReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = project(Path(self.tmp.name) / 'project')

    def baseline(self):
        retrieval(self.root, 'R')
        return s.upstream(self.root, 'R')

    def publish(self, run='S', upstream='R', strict=False):
        _, es = s.upstream(self.root, upstream)
        c, md = candidate(es)
        if strict:
            c['review'].update(method='independent_context', origin='simulated state test only', first_context='A', second_context='B')
        s.prepare(self.root, upstream, run, TASK)
        _, work = common.run_paths(self.root, run, 'synthesize')
        common.write_json(work / 'candidate.json', c)
        (work / 'candidate.md').write_text(md, encoding='utf-8')
        return s.finish(self.root, run)

    def host(self, **changes):
        d = dict(schema=ingest.SCHEMA, url='https://example.com/article', title='Example', publisher=None,
                 publication_date=None, language=None, canonical_hint=None, capture_kind='host_rendered',
                 status='parsed', issues=[], assets=[], units=[{'kind':'paragraph','text':'Example data.'}])
        d.update(changes)
        f = self.root.parent / 'host.json'
        common.write_json(f,d,overwrite=True)
        out=ingest.import_web(d['url'],self.root/'sources',self.root/'library/web',host=f)
        parsed=ingest.parse_document(common.read_bytes(self.root/'sources'/out['path']),'sources/'+out['path'])
        self.assertEqual(out['status'],parsed['parse_status'])
        v.validate_parse(parsed)
        return out,parsed

    def test_P0_01_uncited_tail_all_block_types(self):
        _,es=self.baseline(); c,md=candidate(es)
        first=s.block_lines(s.parse_document(md)['blocks']['P001'])[0]
        variants=[md.rstrip()+' 该国经济必然增长100%。\n',
                  md.replace(first, '- '+first+' 100%'),
                  md.replace(first, '| 指标 | 数值 |\n| --- | --- |\n| '+first+' | 100% |'),
                  md.replace(first, first+'\n额外事实')]
        for invalid in variants:
            with self.subTest(invalid=invalid),self.assertRaises(ValueError): validate(c,invalid,es,TASK)
        self.assertEqual(validate(c,md,es,TASK)['disposition_coverage'],1)

    def test_P0_02_uncited_abstract(self):
        _,es=self.baseline(); c,md=candidate(es)
        for value in (c['abstract']+' 该国经济必然增长100%。',c['abstract']+' 100%'):
            with self.subTest(value=value),self.assertRaisesRegex(ValueError,'uncited trailing content: abstract'):
                validate(dict(c,abstract=value),md,es,TASK)
        validate(c,md,es,TASK)



    def test_P0_04_invalid_web_metadata_all_fields(self):
        for field in ('title','publisher','publication_date','language','canonical_hint'):
            for value in (123,{},'  '):
                with self.subTest(field=field,value=value):
                    result,doc=self.host(**{field:value})
                    self.assertEqual(result['status'],'failed'); self.assertFalse(doc['chunks'])
        p=r.plan(self.root,'R')
        self.assertTrue(any(j['source'].endswith('.web.json') and j['action']=='blocked' for j in p['jobs']))

    def test_P0_05_csv_tsv_lexical_cell_boundaries(self):
        def check(text,literal,value,unit,kind,anchors=(),qualifier=None):
            errors=[]
            v.check_numeric(dict(value=value,unit=unit,value_literal=literal,value_start=text.index(literal),qualifier=qualifier,relation_anchors=[{'quote':a} for a in anchors]),text,0,len(text),errors.append,kind)
            return errors
        self.assertEqual(check('10,20%','10','10','%','csv_row',['%']),[])
        self.assertEqual(check('10\t20%','10','10','%','tsv_row',['%']),[])
        self.assertEqual(check('"1,234",20%','1,234','1234','%','csv_row',['%']),[])
        self.assertTrue(check('10,20%','10,20%','10','%','csv_row'))
        self.assertTrue(check('"1,234%",20%','234%','234','%','csv_row'))
        self.assertTrue(check('约|20%','20%','20','%','table_row',qualifier='约'))
        self.assertEqual(check('日产量 | 430万桶','430万桶','430','万桶/日','visual_transcription',['日产量']),[])
        self.assertTrue(check('日产量 | 430万桶','430万桶','430','万桶/日','visual_transcription'))
        self.assertTrue(check('10,20%','10','10','%','csv_row'))

    def test_P1_01_unsupported_inline_markup(self):
        for text in ('__bold__','___bold___','_italic_','[word][ref]','**__bold__**'):
            with self.subTest(text=text),self.assertRaisesRegex(ValueError,'unsupported inline Markdown'): s.check_inline_syntax(text,bold=True)
        s.check_inline_syntax('**bold**',bold=True)
        s.check_inline_syntax('some_identifier',bold=True)

    def test_P1_02_distinct_homonymous_works(self):
        _,es=self.baseline(); c,md=candidate(es)
        for i,ref in enumerate(c['references']): ref.update(title='Annual Report',date='2026',url=f'https://example.com/report-{i}')
        validate(c,md,es,TASK)
        c['references'][1]['url']=c['references'][0]['url']+'#section'
        with self.assertRaisesRegex(ValueError,'duplicate bibliography URL'): validate(c,md,es,TASK)
        c['references'][1]['url']='https://example.com/report-1'; c['references'][1]['author']=c['references'][0]['author']
        with self.assertRaisesRegex(ValueError,'duplicate bibliography work'): validate(c,md,es,TASK)

    def test_P1_03_resume_receipts_skip_validation(self):
        self.baseline(); jobs=r.plan(self.root,'RI',required='independent_context')['jobs']
        j=jobs[0]; b=common.load_record(self.root/'library/atoms'/(j['key']+'.json'))
        b.update(review_method='independent_context',review_provenance={'origin':'simulated state test only','first_context':'A','second_context':'B'})
        audit=r.commit(self.root,'RI',j['key'],b)
        with patch.object(r,'validate',side_effect=AssertionError('must not repeat validation')):
            self.assertEqual(r.commit(self.root,'RI',j['key'],b),audit)
            with self.assertRaisesRegex(ValueError,'already accepted'): r.commit(self.root,'RI',j['key'],dict(b,review_provenance={'origin':'changed'}))
        out=self.root/'output/.retrieve-RI'; receipt=common.unseal(common.read_json(out/(j['key']+'.json')))
        self.assertEqual((receipt['run'],receipt['key']),('RI',j['key']))
        self.assertEqual(r.load_plan(out)['jobs'][0]['action'],'scan')
        self.assertEqual(r.finish(self.root,'RI')['status'],'blocked')
        j=jobs[1]; b=common.load_record(self.root/'library/atoms'/(j['key']+'.json'))
        b.update(review_method='independent_context',review_provenance={'origin':'simulated state test only','first_context':'A','second_context':'B'})
        r.commit(self.root,'RI',j['key'],b)
        self.assertEqual(r.finish(self.root,'RI')['status'],'passed')

    def test_second_review_receipt_wrong_run_or_mutated_record(self):
        self.baseline(); j=r.plan(self.root,'C',correct=[common.load_record(self.root/'output/R-catalog/plan.json')['jobs'][0]['key']])['jobs'][0]
        b=common.load_record(self.root/'library/atoms'/(j['key']+'.json')); r.commit(self.root,'C',j['key'],b)
        path=self.root/'output/.retrieve-C'/(j['key']+'.json'); receipt=common.unseal(common.read_json(path)); receipt['run']='other'
        common.write_json(path,common.seal(receipt),overwrite=True)
        with self.assertRaisesRegex(ValueError,'another run/job'): r.commit(self.root,'C',j['key'],b)
        self.assertEqual(r.finish(self.root,'C')['status'],'blocked')
        receipt['run']='C';common.write_json(path,common.seal(receipt),overwrite=True)
        b['review_provenance']['origin']='changed'
        common.write_json(self.root/'library/atoms'/(j['key']+'.json'),dict(payload=b,checksum=common.digest(common.canonical(b))),overwrite=True)
        self.assertEqual(r.finish(self.root,'C')['status'],'blocked')

    def test_obsolete_application_protocol_is_rejected_without_changing_publication(self):
        self.baseline()
        final = self.root / 'output/R-catalog'
        frozen = common.file_digest(final / 'audit.json')[0]
        j = common.load_record(final / 'plan.json')['jobs'][0]
        path = r.evidence_path(self.root / 'library', j)
        bundle = common.load_record(path)
        bundle['review_provenance']['protocol'] = 'agent-review'
        for row in bundle['reviews']:
            row['review_receipt'] = '0' * 64
        doc = r.read_parse(self.root / 'library', j)
        self.assertIn('unknown review protocol', v.validate(doc, bundle,
                            parsed_checksum=j['parse_checksum'])['issues'])
        common.save_record(path, bundle, overwrite=True)
        p = r.plan(self.root, 'fresh')
        self.assertEqual(next(job for job in p['jobs'] if job['key'] == j['key'])['action'], 'scan')
        self.assertFalse(path.exists())
        self.assertTrue(list((self.root / 'library/quarantine').glob('*.json')))
        self.assertEqual(common.file_digest(final / 'audit.json')[0], frozen)
        self.assertEqual(r.verify_run(self.root, 'R-catalog')['status'], 'provisional')

    def test_P1_04_web_shared_status(self):
        for units,assets,expected in [([],[],'failed'),([{'kind':'heading','text':'Title'}],[],'partial'),([{'kind':'paragraph','text':'Body'}],[{'kind':'image'}],'partial'),([{'kind':'paragraph','text':'Body'}],[],'parsed')]:
            with self.subTest(units=units,assets=assets): self.assertEqual(self.host(units=units,assets=assets)[0]['status'],expected)
        f=self.root.parent/'article.html';f.write_text('<title>Title</title><article><p>This is a sufficiently long example of the article body for complete HTML capture; no other content is present.</p></article>', encoding='utf-8')
        out=ingest.import_web('https://example.com/article',self.root/'sources',self.root/'library/web',html=f)
        self.assertEqual(out['status'],'parsed')
        doc=ingest.parse_document(common.read_bytes(self.root/'sources'/out['path']),'sources/'+out['path']);v.validate_parse(doc);self.assertEqual(doc['parse_status'],out['status'])

    def test_P1_05_citation_grammar_and_render_boundaries(self):
        _,es=self.baseline(); c,md=candidate(es)
        ids = c['paragraphs'][0]['unit_ids']
        units_by_id = {unit['id']: unit for unit in c['units']}
        first_unit, second_unit = (units_by_id[uid] for uid in ids)
        a, = first_unit['evidence_ids']
        b, = second_unit['evidence_ids']
        for claim in ('第一项。第二项','第一项；第二项'):
            with self.subTest(claim=claim):
                self.assertEqual(s.claim_groups(f'{claim}[{a}]','test'),[(claim,[a])])
        for text in (f'主张[{a}]和另一主张[{b}]',f'主张[{a}][!N001][{b}]',f'主张[{a}][{a}]'):
            with self.subTest(text=text),self.assertRaises(ValueError): s.claim_groups(text,'test')
        self.assertEqual(s.claim_groups(f'第一项6.5%[{a}]；第二项7.2%[{b}]。','test'),
                         [('第一项6.5%',[a]),('第二项7.2%',[b])])
        first=s.block_lines(s.parse_document(md)['blocks']['P001'])[0]
        header = '| 指标 | 预测 |\n| --- | --- |'
        rows = []
        for label, unit, eid in [('A', first_unit, a), ('B', second_unit, b)]:
            claim = unit['statement'].rstrip('。')
            rows.append(f'| {label} | {claim}[{eid}] |')
            unit['statement'] = f'{label} {claim}'
        table = '\n'.join([header, *rows])
        invalid_table = table.replace('| A |', '| **A |').replace(f'[{a}] |', f'[{a}]** |')
        with self.assertRaisesRegex(ValueError,'unsupported inline Markdown'):
            s.parse_document(md.replace(first,invalid_table))
        changed=md.replace(first,table)
        validate(c,changed,es,TASK)
        _,_,publication=s.render_publication(c,s.parse_document(changed,zh=True),es,TASK,s.upstream(self.root,'R')[0])
        self.assertEqual([g['unit_id'] for g in publication['citation_groups'] if g['paragraph_id']=='P001'],ids)

    def test_P1_06_bare_internal_id(self):
        _,es=self.baseline(); c,md=candidate(es); eid=next(iter(es))
        with self.assertRaisesRegex(ValueError,'bare evidence ID'): validate(dict(c,abstract=eid+' '+c['abstract']),md,es,TASK)
        with self.assertRaisesRegex(ValueError,'bare evidence ID'): validate(c,md.replace('# 测试材料','# 测试材料 '+eid),es,TASK)

    def test_P2_06_single_read_publication_bytes(self):
        self.baseline(); counts={}; original=Path.read_bytes
        def count(path):
            counts[path]=counts.get(path,0)+1
            return original(path)
        with patch.object(Path,'read_bytes',count): s.upstream(self.root,'R')
        for run in ('R', 'R-catalog'):
            for name in ('plan.json','evidence.jsonl','audit.json'):
                self.assertEqual(counts.get(self.root/'output'/run/name), 1)

    def test_second_review_nonregular_input_fails_before_open(self):
        self.baseline()
        audit = self.root / 'output/R/audit.json'
        audit.unlink()
        source = self.root / 'source'
        make_nonregular = getattr(os, 'mkfifo', Path.mkdir)
        make_nonregular(audit)
        make_nonregular(source)
        with self.assertRaisesRegex(ValueError, 'non-regular'):
            r.verify_run(self.root, 'R')
        with self.assertRaisesRegex(ValueError, 'non-regular'):
            common.file_digest(source)


if __name__=='__main__': unittest.main(verbosity=2)
