"""Actual producer/consumer contract integration; synthetic evidence, no model-quality claims."""
import tempfile
import unittest
from pathlib import Path

from test_synthesize import project, retrieval, candidate, TASK, s

from research_core import analyze as a
from research_core import common

TASK_A = dict(objective='分析增长机制', language='zh-CN', scope_confirmation='合成测试范围')
CONTRACT = dict(question='为何增长？', scope='示例经济体2026', purpose='解释', criteria='机制证据', constraints='仅合成证据')


def valid_candidate(evidence):
    eid = next(iter(evidence))
    return dict(methods=[dict(id='M001',family='diagnostic',name='ACH',rationale='竞争解释',artifact=dict(format='table',columns=['证据','假设'],rows=[['示例证据','相容']]),limitations=[],evidence_ids=[eid])],
                hypotheses=[dict(id='H001',statement='候选解释',supporting_evidence=[eid],contradicting_evidence=[],assessment='尚待检验')],
                judgments=[dict(id='J001',kind='judgment',statement='合成资料支持候选解释',method_ids=['M001'],hypothesis_ids=['H001'],
                                supporting_evidence=[eid],contradicting_evidence=[],assumptions=[],rationale='引用资料中的解释',
                                alternatives=['其他驱动'],confidence='low',confidence_basis='仅测试资料',limitations=['未证实'],revision_triggers=['新增反证'])],
                dispositions={i:dict(status='used' if i==eid else 'unused',reason='测试范围内的处置') for i in evidence},
                gaps=[dict(question='机制',missing='实际数据',priority='high',supplement='官方统计',status='open')],
                review=dict(method='same_context',origin='工程夹具，不是实际语义审查',findings=['存在未检验的机制'],corrections=[],unresolved=[]),limitations=['模拟测试'])


def fixture_collaboration(generate, prompt, data, **options):

    from research_core import common
    result = generate(prompt, data)
    if options.get("audit") is not None:
        options["audit"].update(receipt_hash=common.key(["synthetic fixture", result]),
                                result_hash=common.key(result))
    return result


class AnalyzeContracts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = project(Path(tmp.name)/'project')
        retrieval(self.root, 'r')
        self.snapshot, self.evidence = a.upstream(self.root,'r')
        self.work = self.root/'output/.analyze-a'

    def prepare(self):
        a.prepare(self.root,'r',None,'a',TASK_A)

    def focus(self):
        self.prepare()
        _, state, _ = a.context(self.root,'a')
        state.update(revision=1,proposal=CONTRACT)
        a.write_research(self.root,'a',state,0)
        a.confirm(self.root,'a',1)
        common.write_json(self.work/'candidate.json',valid_candidate(self.evidence))

    def test_publish_verify_and_exact_reuse(self):
        self.focus()
        self.assertEqual(a.finish(self.root,'a')['status'],'provisional')
        self.assertEqual(a.verify(self.root,'a')['status'],'provisional')
        self.assertEqual(a.reuse(self.root,'r',None,'a',TASK_A,CONTRACT)['status'],'provisional')
        self.assertEqual(a.reuse(self.root,'r',None,'a',TASK_A,dict(CONTRACT,question='另一个问题'))['reason'],'task_changed')
        with self.assertRaises(ValueError):
            a.finish(self.root,'a')
        self.assertFalse(self.work.exists())

    def test_reject_tampered_output_and_upstream(self):
        self.focus()
        a.finish(self.root,'a')
        path=self.root/'output/a/analysis.md'
        path.write_text('tampered', encoding='utf-8')
        with self.assertRaises(ValueError): a.verify(self.root,'a')

    def test_frozen_input_integrity(self):
        self.focus()
        (self.root/'output/r/evidence.jsonl').write_text('{}', encoding='utf-8')
        with self.assertRaises(ValueError): a.finish(self.root,'a')

    def test_unconfirmed_and_unresolved_reject(self):
        self.prepare()
        common.write_json(self.work/'candidate.json',valid_candidate(self.evidence))
        with self.assertRaises(ValueError): a.finish(self.root,'a')
        _, state, _ = a.context(self.root,'a')
        state.update(revision=1,proposal=CONTRACT,next_question=dict(question='是否确认范围',recommendation='确认'))
        a.write_research(self.root,'a',state,0)
        with self.assertRaises(ValueError): a.confirm(self.root,'a',1)

    def test_dialogue_resume_and_revision(self):
        self.prepare()
        _, state, _ = a.context(self.root,'a')
        state.update(revision=1,proposal=CONTRACT,next_question=dict(question='指标？',recommendation='GDP'))
        a.write_research(self.root,'a',state,0)
        state.update(revision=2,decisions=[dict(question='指标？',answer='GDP')],next_question=None)
        a.write_research(self.root,'a',state,1)
        with self.assertRaises(ValueError): a.write_research(self.root,'a',state,1)
        a.confirm(self.root,'a',2)
        with self.assertRaises(ValueError): a.write_research(self.root,'a',state,3)
        self.assertEqual(a.context(self.root,'a')[1]['decisions'],state['decisions'])

    def test_reject_duplicate_question_and_model_confirmation(self):
        self.prepare()
        _, state, _ = a.context(self.root,'a')
        state.update(revision=1,proposal=CONTRACT,decisions=[dict(question='指标？',answer='GDP')],
                     next_question=dict(question='指标？',recommendation='GDP'))
        with self.assertRaises(ValueError): a.write_research(self.root,'a',state,0)
        state.update(next_question=None,confirmed=True)
        with self.assertRaises(ValueError): a.write_research(self.root,'a',state,0)

    def test_all_method_families_and_invalid_method(self):
        for family in a.FAMILIES:
            c=valid_candidate(self.evidence)
            c['methods'][0]['family']=family
            a.validate_candidate(c,self.evidence)
        c['methods'][0]['family']='made_up'
        with self.assertRaises(ValueError): a.validate_candidate(c,self.evidence)

    def test_unknown_and_invalid_evidence(self):
        c=valid_candidate(self.evidence)
        j=c['judgments'][0]
        j['supporting_evidence']=['fake']
        with self.assertRaises(ValueError): a.validate_candidate(c,self.evidence)
        j['supporting_evidence']=[]
        with self.assertRaises(ValueError): a.validate_candidate(c,self.evidence)
        j.update(kind='unknown',confidence='unknown')
        a.validate_candidate(c,self.evidence)

    def test_prediction_requires_time_and_conditions(self):
        c=valid_candidate(self.evidence)
        c['judgments'][0]['kind']='prediction'
        with self.assertRaises((ValueError,KeyError)): a.validate_candidate(c,self.evidence)
        c['judgments'][0].update(time_horizon='2027年',conditions=['假设成立'])
        a.validate_candidate(c,self.evidence)
        c['judgments'][0]['kind']='judgment'
        with self.assertRaises(ValueError): a.validate_candidate(c,self.evidence)

    def test_dispositions_and_structured_artifacts(self):
        c=valid_candidate(self.evidence)
        key=next(iter(c['dispositions']))
        c['dispositions'].pop(key)
        with self.assertRaises(ValueError): a.validate_candidate(c,self.evidence)
        c=valid_candidate(self.evidence)
        c['dispositions'][key]['status']='unused'
        with self.assertRaises(ValueError): a.validate_candidate(c,self.evidence)
        c=valid_candidate(self.evidence)
        c['methods'][0]['artifact']['rows']=[['ragged']]
        with self.assertRaises(ValueError): a.validate_candidate(c,self.evidence)

    def test_research_state_tamper_and_unanswered_question(self):
        self.prepare()
        _,state,_=a.context(self.root,'a')
        state.update(revision=1,proposal=CONTRACT,next_question=dict(question='指标？',recommendation='GDP'))
        a.write_research(self.root,'a',state,0)
        state.update(revision=2,next_question=None)
        with self.assertRaises(ValueError): a.write_research(self.root,'a',state,1)
        common.write_json(self.work/'research.json',state,overwrite=True)
        with self.assertRaises(ValueError): a.context(self.root,'a')

    def test_logic_links_and_equivalent_input_reuse(self):
        self.focus()
        a.finish(self.root,'a')
        page=(self.root/'output/a/analysis.html').read_text(encoding='utf-8')
        self.assertIn('href="#J001"',page)
        self.assertIn('id="J001"',page)
        self.assertIn('<table>',page)
        retrieval(self.root,'r2')
        self.assertEqual(a.reuse(self.root,'r2',None,'a',TASK_A,CONTRACT)['reason'],'input_changed')

    def test_contradictory_roles_and_unresolved_review(self):
        c=valid_candidate(self.evidence)
        j=c['judgments'][0]
        j['contradicting_evidence']=j['supporting_evidence']
        with self.assertRaises(ValueError): a.validate_candidate(c,self.evidence)
        j['contradicting_evidence']=[]
        c['review']['unresolved']=['错误']
        with self.assertRaises(ValueError): a.validate_candidate(c,self.evidence)

    def test_strict_gate_and_no_run_collision(self):
        self.prepare()
        with self.assertRaises(ValueError): common.ensure_available(self.root,'a')
        with self.assertRaises(ValueError): a.prepare(self.root,'r',None,'a',TASK_A)

    def test_html_escape_and_same_context_provenance(self):
        self.focus()
        c=valid_candidate(self.evidence)
        c['judgments'][0]['statement']='<script>alert(1)</script>'
        common.write_json(self.work/'candidate.json',c,overwrite=True)
        a.finish(self.root,'a')
        page=(self.root/'output/a/analysis.html').read_text(encoding='utf-8')
        self.assertNotIn('<script>',page)
        self.assertIn('&lt;script&gt;',page)
        c['review'].update(method='independent_context',first_context='same',second_context='same')
        with self.assertRaises(ValueError): a.validate_candidate(c,self.evidence)

    def test_partial_scope_remains_blocked(self):
        retrieval(self.root,'partial',partial=True)
        with self.assertRaises(ValueError):
            a.prepare(self.root,'partial-catalog',None,'a',TASK_A)

    def test_new_retrieval_does_not_overwrite_analysis(self):
        self.focus()
        a.finish(self.root,'a')
        retrieval(self.root,'r2','Different fixture research question')
        self.assertEqual(a.reuse(self.root,'r2',None,'a',TASK_A,CONTRACT)['reason'],'input_changed')
        self.assertEqual(a.verify(self.root,'a')['status'],'provisional')


    def test_synthesis_input_and_mismatch(self):
        s.prepare(self.root,'r','s',TASK)
        _,work=common.run_paths(self.root,'s','synthesize')
        c,md=candidate(self.evidence)
        common.write_json(work/'candidate.json',c)
        (work/'candidate.md').write_text(md,encoding='utf-8')
        s.finish(self.root,'s')
        a.prepare(self.root,'r','s','a',TASK_A)
        self.assertEqual(a.context(self.root,'a')[0]['input']['synthesis']['run'],'s')
        retrieval(self.root,'r2','Different fixture research question')
        with self.assertRaises(ValueError): a.prepare(self.root,'r2','s','other',TASK_A)

    def test_application_model_dialogue_and_analysis_jobs(self):
        from research_app.stages import analysis as analysis_mod
        from research_app.stages.synthesis import collaboration as collaboration_mod
        from unittest.mock import patch
        self.enterContext(patch.object(collaboration_mod, "run", side_effect=fixture_collaboration))
        direction=dict(question='为何增长？',value='解释',hypothesis='候选机制',method='ACH',
                       gap='缺实际数据',limitation='合成资料',evidence_ids=[next(iter(self.evidence))])
        state=dict(analysis_run='a',analysis_request=dict(retrieve_run='r',synthesis_run=None,task=TASK_A),
                   analysis_revision=0,phase='analysis_explore_queued')
        def initial(*_):
            return dict(directions=[direction],recommendation='建议研究机制',proposal=CONTRACT,
                        next_question=dict(question='指标？',recommendation='GDP'),gaps=['缺统计'])
        analysis_mod.analysis_dialogue_job(self.root,state,initial)
        self.assertEqual(state['phase'],'analysis_review')
        self.assertEqual(state['analysis_revision'],1)
        state.update(phase='analysis_focus_queued',analysis_reply='GDP')
        analysis_mod.analysis_dialogue_job(self.root,state,lambda *_:dict(initial(),next_question=None))
        self.assertEqual(a.context(self.root,'a')[1]['decisions'],[dict(question='指标？',answer='GDP')])
        self.assertEqual(state['analysis_revision'],2)
        analysis_mod.analysis_execute_job(self.root,state,lambda *_:valid_candidate(self.evidence))
        self.assertEqual(state['phase'],'analysis_published')
        self.assertEqual(a.verify(self.root,'a')['status'],'provisional')



    def test_public_search_only_approved_query_and_no_private_payload(self):
        from unittest.mock import patch

        from research_app import chatgpt
        from research_app.stages import analysis as analysis_mod
        from research_app import projects as projects_mod
        state=dict(online=True,provider='chatgpt',ai_settings=projects_mod.resolve_ai_settings('chatgpt'),analysis_web_query='UAE public statistics',
                   analysis_return_phase='analysis_review',phase='analysis_search_queued',private='SECRET')
        result=dict(results=[dict(title='Source',url='https://example.com/report',reason='统计资料')])
        with patch.object(chatgpt,'local_mode',return_value=True), \
                patch.object(chatgpt,'check_login') as login, \
                patch.object(chatgpt,'generate',return_value=result) as generate:
            analysis_mod.analysis_search_job(self.root,state,None)
            login.assert_called_once()
        self.assertEqual(generate.call_args.args[1],{'public_query':'UAE public statistics'})
        self.assertTrue(generate.call_args.kwargs['public_search'])
        self.assertEqual(state['phase'],'analysis_review')
        state['provider']='deepseek'
        with self.assertRaises(ValueError): analysis_mod.analysis_search_job(self.root,state,None)

    def test_explicit_web_capture_uses_retrieve_importer(self):
        from unittest.mock import patch

        from research_core import common
        from research_app import host
        from research_app.stages import analysis as analysis_mod
        from research_app import intake as intake_mod
        raw=b'<html lang="en"><head><meta property="og:site_name" content="Example"/></head><body><article><h1>Public report</h1><p>Sample public research text. This complete synthetic report describes public statistical methodology, annual production estimates, data collection procedures, definitions, coverage, time periods, limitations, and revisions. It explains how published estimates can be compared over time and why the original data must be checked before using these estimates in a research report. The text is exclusively a testing fixture and makes no claim about any actual economy.</p></article></body></html>'
        url='https://example.com/report'
        state=dict(online=True,sources=[dict(source='sources/a.txt',label='a',hash=common.file_digest(self.root/'sources/a.txt')[0])],
                   books={},analysis_web_url=url,analysis_run='a',phase='analysis_web_queued',history=[],feedback=[])
        with patch.object(host,'public_html',return_value=(raw,url,{'status':200})):
            analysis_mod.analysis_web_job(self.root,state,None)
        self.assertEqual(state['phase'],'bibliography_review')
        self.assertNotIn('analysis_run',state)
        source=state['sources'][-1]['source']
        self.assertTrue((self.root/source).is_file())
        self.assertTrue((self.root/'library/web/registry.json').is_file())
        self.assertEqual(intake_mod.parsed_upload(self.root,source)['web']['url'],url)
        self.assertFalse(state['books'][source]['confirmed'])

    def _web_preview_state(self,body):
        from unittest.mock import patch
        from research_core import common
        from research_app import host
        from research_app.stages import analysis as analysis_mod
        url='https://example.com/report'
        raw=('<html lang="en"><body><article><h1>Public report</h1>'+body+'</article></body></html>').encode()
        state=dict(online=True,sources=[dict(source='sources/a.txt',label='a',hash=common.file_digest(self.root/'sources/a.txt')[0])],
                   books={},analysis_web_url=url,analysis_run='a',phase='analysis_web_queued',history=[],feedback=[])
        with patch.object(host,'public_html',return_value=(raw,url,{'status':200})):
            analysis_mod.analysis_web_job(self.root,state,None)
        return state['books'][state['sources'][-1]['source']]

    def test_web_capture_review_has_snapshot_preview_with_special_characters(self):
        para='Synthetic <b>&amp;</b> "quoted" 数据 '+'public statistical methodology and annual estimates. '*4
        book=self._web_preview_state('<p>'+para+'</p><p>Second paragraph with enough words to be kept as a block of text.</p>')
        self.assertIn('Public report',book['preview'][0]['text'])
        self.assertTrue(any('数据' in b['text'] and '"quoted"' in b['text'] for b in book['preview']))
        self.assertFalse(book['preview_truncated'])

    def test_web_capture_preview_is_bounded_and_flagged(self):
        from research_app.stages import analysis as analysis_mod
        body=''.join(f'<p>Paragraph {i} '+'public statistical methodology. '*8+'</p>' for i in range(analysis_mod.WEB_PREVIEW_BLOCKS+5))
        book=self._web_preview_state(body)
        self.assertEqual(len(book['preview']),analysis_mod.WEB_PREVIEW_BLOCKS)
        self.assertTrue(book['preview_truncated'])
        self.assertTrue(all(len(b['text'])<=analysis_mod.WEB_PREVIEW_CHARS for b in book['preview']))

    def test_web_page_with_pictures_imports_its_text_and_counts_the_skipped_ones(self):
        para = '<p>' + 'public statistical methodology and annual estimates. ' * 4 + '</p>'
        book = self._web_preview_state(para + '<img src="/a.png" alt="chart"><figure><svg><text>42</text></svg></figure>')
        self.assertEqual(book['skipped_images'], 2)
        self.assertNotIn('42', ' '.join(block['text'] for block in book['preview']))

    def test_web_page_with_embedded_media_is_still_rejected(self):
        para = '<p>' + 'public statistical methodology and annual estimates. ' * 4 + '</p>'
        with self.assertRaisesRegex(ValueError, '图片或多媒体'):
            self._web_preview_state(para + '<iframe src="https://example.com/embed"></iframe>')

    def test_incomplete_web_preflight_does_not_change_corpus(self):
        from unittest.mock import patch

        from research_app import host
        from research_app.stages import analysis as analysis_mod
        url='https://example.com/preview'
        state=dict(online=True,sources=[],books={},analysis_web_url=url,analysis_run='a')
        with patch.object(host,'public_html',return_value=(b'<html><h1>Preview</h1></html>',url,{})):
            with self.assertRaises(ValueError): analysis_mod.analysis_web_job(self.root,state,None)
        self.assertEqual(state['sources'],[])
        self.assertFalse((self.root/'sources/web').exists())
        self.assertEqual(state['analysis_run'],'a')

    def test_incomplete_web_message_is_chinese_without_raw_diagnostics(self):
        from unittest.mock import patch

        from research_app import host
        from research_app.stages import analysis as analysis_mod
        url='https://example.com/preview'
        state=dict(online=True,sources=[],books={},analysis_web_url=url,analysis_run='a')
        with patch.object(host,'public_html',return_value=(b'<html><h1>Preview</h1></html>',url,{})):
            with self.assertRaises(ValueError) as caught: analysis_mod.analysis_web_job(self.root,state,None)
        message=str(caught.exception)
        self.assertIn('网页未完整解析，未纳入资料',message)
        self.assertIn('页面正文过短',message)
        self.assertFalse(any('a'<=c.lower()<='z' for c in message.replace('https','')),message)

    def test_web_issue_text_covers_every_known_diagnostic(self):
        import re
        from pathlib import Path
        from research_app.stages import analysis as analysis_mod
        source=(Path(__file__).resolve().parents[1]/'research_core/ingest.py').read_text(encoding='utf-8')
        web=source[source.index('def parse_html'):source.index('def parse_status')]+source[source.index('def snapshot_units'):source.index('return units,list(dict.fromkeys(issues)),metadata')]
        known=set(re.findall(r"issues\.append\('([^']+)'\)",web))
        self.assertTrue(known)
        self.assertEqual(known-set(analysis_mod.WEB_ISSUE_TEXT),set())
        for text in analysis_mod.WEB_ISSUE_TEXT.values():
            self.assertIsNone(re.search('[A-Za-z]',text),text)
        self.assertIn('/x.png',analysis_mod.web_issue_text('unresolved web asset: https://e.com/x.png'))
        with self.assertRaisesRegex(ValueError,'未识别'): analysis_mod.web_issue_text('brand new issue')


if __name__ == '__main__':
    unittest.main()
