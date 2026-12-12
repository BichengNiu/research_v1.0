"""Retrieval, validation and publication integrity regressions. No network or model calls."""
import html, io, json, os, re, tempfile, unittest, zipfile
from pathlib import Path
from unittest.mock import patch
from test_synthesize import project, retrieval, candidate, s, TASK, symlink_fixture, validate
import common, ingest, retrieve as r, validate as v, report


class RetrievalCase(unittest.TestCase):
    """A temporary project with the baseline retrieval published as run R."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = project(Path(self.tmp.name) / 'project')

    def baseline(self):
        retrieval(self.root, 'R')
        return s.upstream(self.root, 'R')


class AuditFixes(RetrievalCase):
    def synthesis(self):
        snap,es=self.baseline(); c,md=candidate(es)
        s.prepare(self.root,'R','S',TASK); _,work=s.run_paths(self.root,'S','synthesize')
        common.write_json(work/'candidate.json',c); (work/'candidate.md').write_text(md, encoding='utf-8')
        s.finish(self.root,'S'); return c,md,es
    def bundle(self,j): return common.load_record(self.root/'library/atoms'/(j['key']+'.json'))
    def parse(self,j): return common.load_record(self.root/'library/parsed'/(j['parse_key']+'.json'))
    def host(self,empty=False):
        f=self.root.parent/'host.json'; d=dict(schema=ingest.SCHEMA,url='https://example.com/article',title='Example',publisher=None,publication_date=None,language=None,canonical_hint=None,capture_kind='host_rendered',status='parsed',issues=[],assets=[],units=[] if empty else [{'kind':'paragraph','text':'Weather report.'}]); common.write_json(f,d,overwrite=True); return f
    def web(self,**kw): return ingest.import_web('https://example.com/article',self.root/'sources',self.root/'library/web',**kw)
    def test_P0_01_explicit_correction(self):
        self.baseline(); old=common.file_digest(self.root/'output/R/evidence.jsonl')[0]
        j=common.load_record(self.root/'output/R-catalog/plan.json')['jobs'][0]
        p=r.plan(self.root,'C',correct=[j['key']]); self.assertEqual(p['jobs'][0]['action'],'scan')
        b=self.bundle(j); b['evidence'][0]['classification_reason']='修正分类理由（测试）'
        r.commit(self.root,'C',j['key'],b); self.assertEqual(r.finish(self.root,'C')['status'],'provisional')
        self.assertEqual(common.file_digest(self.root/'output/R/evidence.jsonl')[0],old)
        self.assertNotEqual(common.file_digest(self.root/'output/C/evidence.jsonl')[0],old)
        self.assertEqual(self.bundle(j)['evidence'][0]['classification_reason'],'修正分类理由（测试）')
    def test_P0_02_strict_no_partial(self):
        r.plan(self.root,'strict',required='independent_context')
        self.assertEqual(r.finish(self.root,'strict',allow_partial=True)['status'],'blocked')
        self.assertFalse((self.root/'output/strict').exists())
    def test_P0_03_all_cells(self):
        for kind,text,expected in [('table_row','10 | 20 | 30',['10','20','30']),('visual_text','Oil | 20',['20']),('visual_transcription','20',['20']),('csv_row','Oil,20',['20']),('csv_row','10,20%',['10','20%']),('tsv_row','Oil\t20',['20']),('csv_row','Oil,"1,234"',['1,234'])]:
            with self.subTest(kind=kind,text=text): self.assertEqual([x[2] for x in v.numeric_spans({'kind':kind,'text':text})],expected)
        err=[]; v.check_numeric(dict(value='20',unit='%',value_literal='20%',value_start=3,qualifier=None),'10,20%',0,6,err.append,'csv_row'); self.assertEqual(err,[])
    def test_P0_04_range(self):
        for text in ('10–20%','10%–20%'):
            err=[]; v.check_numeric(dict(value='20',unit='%',value_literal='20%',value_start=text.index('20%'),qualifier=None),text,0,len(text),err.append); self.assertTrue(err)
        err=[]; v.check_numeric(dict(value='10–20',unit='%',value_literal='10–20%',value_start=0,qualifier=None),'10–20%',0,6,err.append); self.assertEqual(err,[])
    def test_P0_05_field_types(self):
        self.baseline(); j=common.load_record(self.root/'output/R-catalog/plan.json')['jobs'][0]; doc=self.parse(j)
        for k,value in [('original_institution',123),('basis',{}),('reference_period',False),('context_for',[])]:
            b=self.bundle(j); b['evidence'][0][k]=value; self.assertEqual(v.validate(doc,b)['status'],'blocked',k)
        doc['chunks'][0]['kind']=False
        with self.assertRaises(ValueError): v.validate_parse(doc)
    def test_P0_06_empty_host(self):
        out=self.web(host=self.host(True)); self.assertEqual(out['status'],'failed'); d=ingest.parse_document((self.root/'sources'/out['path']).read_bytes(),'sources/'+out['path']); self.assertEqual(d['parse_status'],'failed')
    def test_P0_07_journal_recovery(self):
        f=self.host(); self.web(host=f); real=ingest.atomic
        def fail(path,data):
            if path.name=='registry.json': raise OSError('injected registry failure')
            return real(path,data)
        with patch('ingest.atomic',side_effect=fail), self.assertRaises(OSError): self.web(host=f,refresh=True)
        self.assertTrue((self.root/'library/web/pending.json').exists())
        with self.assertRaisesRegex(ValueError,'unfinished web import'): r.plan(self.root,'bad')
        result=self.web(host=f,refresh=True); self.assertEqual(result['status'],'parsed'); self.assertFalse((self.root/'library/web/pending.json').exists())
        self.assertEqual(common.file_digest(self.root/'sources'/result['path'])[0],result['source_hash'])
    def test_refresh_preserves_previous_snapshot_and_blocks_failed_current_capture(self):
        first = self.web(host=self.host())
        target = self.root/'sources'/first['path']
        original = target.read_bytes()
        store = self.root/'library/web'
        same = self.web(host=self.host(), refresh=True)
        self.assertEqual(same['source_hash'], first['source_hash'])
        self.assertFalse((store/'snapshots').exists())
        def fail(_):
            # The current snapshot is still intact while acquisition is attempted.
            self.assertEqual(target.read_bytes(), original)
            raise OSError('network unavailable')
        failed = self.web(refresh=True, fetcher=fail)
        self.assertEqual(failed['status'], 'failed')
        self.assertEqual(failed['previous_hash'], first['source_hash'])
        archived = store/'snapshots'/(first['source_hash'][7:]+'.json')
        self.assertEqual(archived.read_bytes(), original)
        self.assertEqual(common.file_digest(archived)[0], first['source_hash'])
        plan = r.plan(self.root, 'failed-refresh')
        web_job = next(j for j in plan['jobs'] if j['source'] == 'sources/'+first['path'])
        self.assertEqual(web_job['action'], 'blocked')
        recovered = self.web(host=self.host(), refresh=True)
        self.assertEqual(recovered['source_hash'], first['source_hash'])
        self.assertEqual(archived.read_bytes(), original)
    def test_changed_web_snapshot_preserves_exact_previous_bytes(self):
        first = self.web(host=self.host())
        target = self.root/'sources'/first['path']
        original = target.read_bytes()
        fixture = self.host()
        data = common.read_json(fixture)
        data['units'][0]['text'] = 'A revised weather report.'
        common.write_json(fixture, data, overwrite=True)
        changed = self.web(host=fixture, refresh=True)
        self.assertNotEqual(changed['source_hash'], first['source_hash'])
        self.assertEqual(changed['previous_hash'], first['source_hash'])
        self.assertEqual((self.root/'library/web/snapshots'/(first['source_hash'][7:]+'.json')).read_bytes(), original)
        self.assertEqual(common.file_digest(target)[0], changed['source_hash'])
    def test_P0_08_claim_group(self):
        _,es=self.baseline(); c,md=candidate(es); md=md.replace(']。机构B预计2026年石油GDP增长7.2%[','][')
        with self.assertRaises(ValueError): validate(c,md,es,TASK)
    def test_P0_09_docx(self):
        buf=io.BytesIO(); w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'; m='http://schemas.openxmlformats.org/officeDocument/2006/math'; xml=f'<w:document xmlns:w="{w}" xmlns:m="{m}"><w:body><w:p><m:oMath><m:r><m:t>GDP=C+I+G+NX</m:t></m:r></m:oMath></w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>2026</w:t></w:r></w:p><w:p><w:r><w:t>2027</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>'
        with zipfile.ZipFile(buf,'w') as z:z.writestr('word/document.xml',xml)
        doc=ingest.parse_document(buf.getvalue(),'sources/test.docx'); self.assertEqual(doc['parse_status'],'parsed',doc); self.assertEqual([c['text'] for c in doc['chunks']],['GDP=C+I+G+NX','2026\n2027'])
    def test_P1_01_extra_files(self):
        self.synthesis(); (self.root/'output/S/extra.txt').write_text('x', encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'publication files'): s.reuse(self.root,'R','S',TASK)
    def test_P1_02_integrity_before_task(self):
        self.synthesis(); (self.root/'output/S/synthesis.html').write_text('corrupt', encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'output hash mismatch'): s.reuse(self.root,'R','S',dict(TASK,objective='changed'))
    def test_P1_03_shared_gate(self):
        self.baseline(); (self.root/'output/R/extra.txt').write_text('x', encoding='utf-8')
        for fn in (r.verify_run,s.upstream):
            with self.assertRaisesRegex(ValueError,'selection publication file mismatch'): fn(self.root,'R')
    def test_P1_04_run_collision(self):
        self.baseline(); r.plan(self.root,'A')
        with self.assertRaises(ValueError): s.prepare(self.root,'R','A',TASK)
        s.prepare(self.root,'R','B',TASK)
        with self.assertRaises(ValueError): r.plan(self.root,'B')
    def test_P1_05_unresolved_visual(self):
        fixture=Path(__file__).parent/'fixtures/word-visuals.json'; raw=next((Path(__file__).parents[1]/'project/sources').glob('*.docx')).read_bytes(); adapter=next(iter(common.read_json(fixture).values())); doc=ingest.parse_document(raw,'sources/test.docx',adapter); v.validate_parse(doc)
        doc['visuals'][0]['resolved']=False
        with self.assertRaises(ValueError): v.validate_parse(doc)
    def test_P1_06_normalized_context(self):
        self.assertFalse(common.distinct_contexts({'first_context':'A','second_context':' A '}))
        with self.assertRaisesRegex(ValueError,'distinct context'): s.validate_review(dict(method='independent_context',origin='test',coverage_note='test',fidelity_note='test',unresolved=[],first_context='A',second_context=' A '))
    def test_P1_07_exact_overlap(self):
        result=report.paint('abcdef',[(0,4,'quote-hit','E1'),(2,6,'value-hit','E2')]); pairs=[json.loads(html.unescape(x)) for x in re.findall('data-pairs="([^"]+)"',result)]; self.assertIn([['quote-hit','E1'],['value-hit','E2']],pairs)
    def test_P1_08_comments(self):
        d=ingest.parse_html(b'<html><head><title>Title</title></head><body><article><p>Substantive article text with sufficient words for an ordinary saved HTML capture.</p><!-- invisible comment --></article></body></html>','https://example.com/article'); self.assertNotIn('invisible comment',str(d)); self.assertTrue(d['units'])
    def test_P1_09_safe_saved_html(self):
        source = self.root.parent / 'raw.html'
        source.write_text('<title>x</title><p>text</p>', encoding='utf-8')
        link = source.with_name('link.html')
        with symlink_fixture(link, source):
            result = self.web(html=link)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('symlink', str(result['issues']))
    def test_P1_10_atomic_cleanup(self):
        p=self.root/'target'; p.write_bytes(b'old'); before=set(self.root.iterdir())
        with patch('common.os.fsync',side_effect=OSError('test')), self.assertRaises(OSError): common.atomic(p,b'new')
        self.assertEqual(set(self.root.iterdir()),before); self.assertEqual(p.read_bytes(),b'old')
    def test_P1_11_markdown(self):
        for text in ('`code`','![image](x)','**`code`**','**![image]**','~~text~~'):
            with self.subTest(text=text), self.assertRaises(ValueError): s.check_inline_syntax(text,bold=True)
        s.check_inline_syntax('**bold**',bold=True)
    def test_P1_12_work_identity(self):
        _,es=self.baseline(); c,md=candidate(es)
        for ref in c['references']: ref.update(author='同一作者',title='《同一报告》')
        with self.assertRaisesRegex(ValueError,'duplicate bibliography work'): validate(c,md,es,TASK)
    def test_P1_13_search_fields(self):
        _,es=self.baseline(); h=(self.root/'output/R-catalog/report.html').read_text(encoding='utf8'); rows={i:html.unescape(x) for i,x in re.findall(r'<tr id="(E[0-9a-f]{24})"[^>]*data-search="([^"]*)"',h)}; self.assertTrue(rows)
        for e in (es.values() if isinstance(es,dict) else es):
            self.assertTrue(all(str(e[k]) in rows[e['id']] for k in ('summary','indicator') if e.get(k) is not None))
            if e.get('reference_period') is not None: self.assertIn(e['reference_period'],rows[e['id']])
        self.assertNotIn('source_hash',h.split('<h2 id="appendix">')[0])
    def test_P1_14_visual_metadata(self):
        raw=next((Path(__file__).parents[1]/'project/sources').glob('*.docx')).read_bytes(); adapter=next(iter(common.read_json(Path(__file__).parent/'fixtures/word-visuals.json').values())); doc=ingest.parse_document(raw,'sources/test.docx',adapter); self.assertTrue(doc['visuals']); self.assertTrue(all(x.get('method') and x.get('review_note') for x in doc['visuals']))
    def test_P1_15_raw_archive(self):
        f=self.root.parent/'raw.html'; f.write_text('<title>Article</title><article><p>A substantive article body with research information about the economy.</p></article>', encoding='utf-8'); self.web(html=f); raw=next((self.root/'library/web/raw').glob('*.html')); raw.write_text('corrupt', encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'raw archive hash mismatch'): self.web()
        with self.assertRaisesRegex(ValueError,'raw archive hash mismatch'): r.plan(self.root,'bad')
    def test_P1_16_all_important_omitted(self):
        _,es=self.baseline(); c,md=candidate(es); omit=set(c['units'][0]['evidence_ids']); uid=c['units'][0]['id']; c['units']=c['units'][1:]; c['paragraphs'][0]['unit_ids'].remove(uid)
        for eid,d in c['dispositions'].items(): d.update(important=eid in omit)
        # Only the omitted claims are important here, so the remaining direct forecast is reclassified as indirect.
        es={eid:dict(row,relevance='direct' if eid in omit else 'indirect') for eid,row in es.items()}
        for eid in omit:c['dispositions'][eid]=dict(status='omitted',important=True,reason='test')
        md=re.sub(r'机构A预计2026年石油GDP增长6\.5%\[E[0-9a-f]{24}\]。','',md); c['abstract']=md.split('<!-- P001 -->\n')[1].split('\n')[0]
        for ref in c['references']:ref['evidence_ids']=[x for x in ref['evidence_ids'] if x not in omit]
        c['limitations'],c['review']=s.current_disclosures(c['limitations'],c,es,True)
        with self.assertRaisesRegex(ValueError,'all important evidence omitted'): validate(c,md,es,TASK)
    def test_P1_17_frozen_capture_receipts(self):
        f=self.host(); self.web(host=f); a=r.plan(self.root,'A'); self.web(host=f,refresh=True); b=r.plan(self.root,'B'); self.assertEqual(a['inventory'],b['inventory']); self.assertNotEqual(a['web_captures'],b['web_captures']); self.assertEqual(a['web_captures'][0]['source_hash'],b['web_captures'][0]['source_hash'])
    def test_P1_18_shared_cli(self):
        self.assertIs(r.cli_result,s.cli_result); self.assertIs(r.cli_result,ingest.cli_result)
    def test_P2_05_and_06_frozen_acceptance(self):
        self.baseline(); r.plan(self.root,'reuse')
        with patch('retrieve.validate',side_effect=AssertionError('unnecessary revalidation')): a=r.finish(self.root,'reuse')
        self.assertEqual(a['metrics']['reused'],2); self.assertTrue(all('coverage' in p for p in a['profiles']))


    def test_second_audit_publication_empty_directory(self):
        self.baseline(); (self.root/'output/R/unused').mkdir()
        for fn in (r.verify_run,s.upstream):
            with self.assertRaisesRegex(ValueError,'empty publication directory'): fn(self.root,'R')
    def test_second_audit_unsupported_chunk_kind(self):
        self.baseline(); j=common.load_record(self.root/'output/R-catalog/plan.json')['jobs'][0]; doc=self.parse(j)
        doc['chunks'][0]['kind']='not_a_supported_kind'
        with self.assertRaisesRegex(ValueError,'invalid chunk fields'): v.validate_parse(doc)
    def test_second_audit_naked_citation(self):
        _,es=self.baseline(); c,md=candidate(es)
        md=md.replace('。机构B预计2026年石油GDP增长7.2%','。')
        with self.assertRaisesRegex(ValueError,'preceding claim'): validate(c,md,es,TASK)
    def test_second_audit_alias_archive_checked_once(self):
        f=self.root.parent/'raw.html'; f.write_text('<title>Article</title><article><p>A substantive article body with research information about the economy.</p></article>', encoding='utf-8'); result=self.web(html=f)
        reg=self.root/'library/web/registry.json'; data=common.read_json(reg); data['https://example.com/alias']=next(iter(data.values())); common.write_json(reg,data,overwrite=True)
        row={'source':'sources/'+result['path'],'source_hash':result['source_hash']}
        with patch('ingest.file_digest',wraps=ingest.file_digest) as check:
            self.assertEqual(len(ingest.capture_receipts(reg.parent,[row])),1)
            self.assertEqual(check.call_count,1)


class FinalReview(RetrievalCase):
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


if __name__=='__main__': unittest.main()
