"""Duplicate findings are recorded while both original sentences stay in the draft."""
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app import calls as calls_mod
from research_core import common
from research_app.stages.synthesis import context as context_mod
from research_app.stages.synthesis import contracts as contracts_mod
from research_app.stages.synthesis import pipeline as pipeline_mod
from research_app.stages.synthesis import patch as patch_mod
from research_app.stages.synthesis import plan as plan_mod
from research_app.stages.synthesis import review as review_mod
import test_synthesize as synthesis_fixture


def eid(number):
    return f"E{number:024x}"


def paragraph(*claims, **extra):
    return dict(kind="paragraph", claims=list(claims), **extra)


class RevisionDeletionTests(unittest.TestCase):
    FACT = "机构A预计2026年石油GDP增长6.5%。"
    OTHER = "机构A认为石油增产是增长动力。"

    def test_review_notice_discloses_changed_or_missing_location(self):
        sections = [dict(draft=dict(title='甲', blocks=[paragraph(dict(text='原文', evidence_ids=[]),
                                                                     dict(text='另一句', evidence_ids=[]))]))]
        issue = dict(section=0, block=0, claim=0, other=dict(section=0, block=0, claim=1), problem='重复')
        finding = review_mod.duplicate_finding(sections, issue, {})
        self.assertTrue(review_mod.final_duplicate_notice(sections, finding).startswith('审查指出'))
        sections[0]['draft']['blocks'][0]['claims'][0]['text'] = '修订后'
        self.assertTrue(review_mod.final_duplicate_notice(sections, finding).startswith('原审查位置已变化或失效'))
        calls = []
        def judge(units):
            calls.append(units)
            return 'different'
        self.assertIn('原文', review_mod.final_duplicate_notice(sections, finding, {}, judge))
        self.assertEqual(calls[0][0]['text'], '修订后')
        notice = review_mod.final_duplicate_notice(sections, finding, {}, lambda _: 'redundant')
        self.assertIn('修订后', notice)
        self.assertIn('原文', notice)
        self.assertIn('未确认与历史位置对应', notice)
        self.assertIn('原位置现有内容判为部分重复',
                      review_mod.final_duplicate_notice(sections, finding, {}, lambda _: 'partial'))
        sections[0]['draft']['blocks'].clear()
        self.assertTrue(review_mod.final_duplicate_notice(sections, finding, {}, judge).startswith('原审查位置已变化或失效'))
        self.assertEqual(len(calls), 1)

    def test_inserted_block_does_not_discard_historical_duplicate(self):
        first = paragraph(dict(text='原先第一句', evidence_ids=[]))
        second = paragraph(dict(text='原先第二句', evidence_ids=[]))
        sections = [dict(draft=dict(title='甲', blocks=[first, second]))]
        issue = dict(section=0, block=0, claim=0, other=dict(section=0, block=1, claim=0), problem='重复')
        finding = review_mod.duplicate_finding(sections, issue, {})
        sections[0]['draft']['blocks'].insert(0, paragraph(dict(text='新插入的句子', evidence_ids=[])))
        calls = []
        def judge(units):
            calls.append([unit['text'] for unit in units])
            return 'different'
        notice = review_mod.final_duplicate_notice(sections, finding, {}, judge)
        self.assertEqual(calls, [['新插入的句子', '原先第一句']])
        self.assertIn('原审查位置已变化或失效', notice)
        self.assertIn('原先第一句', notice)
        self.assertIn('原先第二句', notice)

    def test_reordered_blocks_keep_original_finding_when_current_pair_differs(self):
        sections = [dict(draft=dict(title='甲', blocks=[paragraph(dict(text='甲句', evidence_ids=[])),
                                                     paragraph(dict(text='乙句', evidence_ids=[])),
                                                     paragraph(dict(text='丙句', evidence_ids=[]))]))]
        issue = dict(section=0, block=0, claim=0, other=dict(section=0, block=1, claim=0), problem='重复')
        finding = review_mod.duplicate_finding(sections, issue, {})
        sections[0]['draft']['blocks'].reverse()
        notice = review_mod.final_duplicate_notice(sections, finding, {}, lambda _: 'analysis')
        self.assertIn('原审查位置已变化或失效', notice)
        self.assertIn('甲句', notice)
        self.assertIn('乙句', notice)

    def test_rejudging_table_note_includes_the_tables_cited_evidence(self):
        evidence_id = eid(1)
        table = dict(kind='table', headers=['项目', '数值'], note='旧表注',
                     rows=[dict(cells=['合计', '100'], evidence_ids=[evidence_id])])
        sections = [dict(draft=dict(title='甲', blocks=[table, paragraph(dict(text='另一处', evidence_ids=[]))]))]
        issue = dict(section=0, block=0, claim=None, other=dict(section=0, block=1, claim=0), problem='重复')
        finding = review_mod.duplicate_finding(sections, issue, {})
        table['note'] = '修订后表注'
        received = []
        notice = review_mod.final_duplicate_notice(sections, finding, {},
                                                   lambda units: received.extend(units) or 'different')
        self.assertEqual(received[0]['evidence_ids'], [evidence_id])
        self.assertIn('旧表注', notice)

    def test_review_duplicate_requires_an_exact_second_location(self):
        draft = {'blocks': [paragraph(dict(text=self.FACT), dict(text=self.OTHER))]}
        reviewer = patch_mod.ReviewPatch({}, {}, True)
        issue = dict(type='repeated_fact', section=None, block=0, claim=0,
                     other=dict(section=None, block=0, claim=1))
        self.assertIsNone(reviewer.location_error(draft, issue))
        for other in (dict(section=1, block=0, claim=1), dict(section=None, block=0, claim=None)):
            self.assertIsNotNone(reviewer.location_error(draft, {**issue, 'other': other}))

    def run_synthesis(self, *, repeated=FACT, review=False, audit=False, temp=None, other=OTHER, verdict=None, fact=FACT, note_review=False):
        ids = [eid(number) for number in range(3)]
        texts = (fact, repeated, other)
        evidence = {key: dict(id=key, source="sources/a.txt", location=f"line {number}", quote=text, summary=text,
                              original_institution="机构A", value=None, information_type="分析解释")
                    for number, (key, text) in enumerate(zip(ids, texts))}
        evidence[ids[1]].update(relevance="direct", information_type="预测/估计数据")
        requests = []

        def model(prompt, data):
            if prompt == contracts_mod.DUPLICATE_PROMPT:
                return {"verdicts": [dict(pair=row["pair"], verdict=verdict, replacement=None)
                                     for row in data["pairs"]] if verdict else []}
            requests.append((prompt, data))
            if prompt.startswith("Plan one coherent"):
                return dict(title="研究材料", topics=["第一组判断", "第二组判断"])
            if prompt.startswith("Assign each supplied atom"):
                return {"assignments": {str(group["index"]): "T1" if group["atoms"][0]["index"] == 0 else "T2"
                                        for group in data["groups"]}}
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": [dict(severity="major", section=1, block=0, claim=0, target="第二组首句",
                                        type='repeated_fact', other=dict(section=0, block=0, claim=None if note_review else 0),
                                        problem="与第一组重复", evidence="同一预测", suggestion="记录")]
                        if review and "sections" in data["draft"] else []}
            if prompt.startswith("COLLABORATION main adjudication"):
                raise AssertionError('duplicate finding must not trigger adjudication')
            if prompt.startswith("COLLABORATION targeted verification"):
                return {"checks": {"A1": {"status": "resolved", "reason": "已删除"}}, "regressions": []}
            if prompt.startswith("Audit reviewed sections"):
                found = [dict(sections=[1, 0], block=0, claim=0, type="repeated_fact",
                              other=dict(section=0, block=0, claim=0),
                              problem="第二组重复第一组的预测")] if audit else []
                return {"issues": found}
            if prompt.startswith("Repair only the supplied failing blocks"):
                if "sentences" not in data:  # drafting repair: nothing to add
                    return {"additions": []}
                return {"patches": []}
            if prompt.startswith("Check the supplied editable limitations"):
                return {"stale": {}}
            if prompt.startswith("Synthesize global abstract"):
                return {"abstract": [dict(text=other, evidence_ids=[ids[2]])]}
            claims = [dict(text=row["quote"], evidence_ids=[key]) for key, row in data["evidence"].items()]
            return {"blocks": [dict(kind="table", headers=["item"], rows=[dict(cells=[claim["text"]], evidence_ids=claim["evidence_ids"]) for claim in claims], note="review note") if note_review else paragraph(*claims)]}

        def stored_outline(ctx, path):
            outline = dict(title="研究材料", sections=[dict(title="第一组判断", items=[0]),
                                                       dict(title="第二组判断", items=[1, 2])])
            common.save_record(path, outline, overwrite=True)
            return outline

        outline = patch.object(plan_mod, "synthesis_outline", stored_outline)
        payload = dict(task=synthesis_fixture.TASK, scope="研究事项", evidence=evidence, feedback=[])
        with TemporaryDirectory() as scratch, outline:
            candidate, markdown = pipeline_mod.run(context_mod.SynthesisContext(
                task=synthesis_fixture.TASK, evidence=evidence, books={"sources/a.txt": {"fields": {}}},
                instructions="Synthesize all evidence", payload=payload, generate=calls_mod.bounded(model),
                root=Path(temp or scratch) / 'first'))
        return candidate, markdown, ids, requests











    def test_an_unjudged_pair_is_recorded_in_the_run_directory_only(self):
        with TemporaryDirectory() as temp:
            candidate, markdown, ids, _ = self.run_synthesis(audit=True, temp=temp)
            record = common.load_record(Path(temp) / "first" / "numeric-duplicate-notices.json")
        self.assertEqual(candidate['dispositions'][ids[1]]['status'], 'included')
        self.assertEqual(markdown.count('6.5%'), 2)
        self.assertTrue(any('拿不准' in note for note in record['notes']))
        self.assertFalse(any('拿不准' in text for text in candidate['limitations']))

    def test_a_repeat_is_recorded_without_changing_the_draft(self):
        with TemporaryDirectory() as temp:
            candidate, markdown, ids, _ = self.run_synthesis(verdict='redundant', temp=temp)
            record = common.load_record(Path(temp) / 'first' / 'numeric-duplicate-notices.json')
        self.assertEqual(candidate['dispositions'][ids[1]]['status'], 'included')
        self.assertEqual(markdown.count('6.5%'), 2)
        self.assertTrue(any('模型判为重复' in note and '6.5' in note for note in record['notes']))
        # Both places are named as the reader counts them: section, paragraph and sentence of the draft.
        located = re.findall(r'第(\d+)节第(\d+)段第\d+句：', next(n for n in record['notes'] if '模型判为重复' in n))
        self.assertEqual(len(located), 2)
        for heading, paragraph in located:
            part = markdown.split('<!-- P%03d -->' % int(paragraph))
            self.assertEqual((len(part), part[0].count('\n## ')), (2, int(heading)))
        self.assertFalse(any('模型判为重复' in text for text in candidate['limitations']))

    def test_a_committed_draft_without_its_sealed_copy_keeps_its_checklist(self):
        # The previous version saved duplicate judgements under another identity; they never enter the draft.
        with TemporaryDirectory() as temp:
            _, markdown, _, _ = self.run_synthesis(verdict='redundant', temp=temp)
            large = Path(temp) / 'first'
            notices = (large / 'numeric-duplicate-notices.json').read_bytes()
            for path in [large / 'sealed.json', *large.glob('duplicate-*.json')]:
                path.unlink()
            _, again, _, requests = self.run_synthesis(temp=temp)
            self.assertEqual((again, requests, list(large.glob('duplicate-*.json'))), (markdown, [], []))
            self.assertEqual((large / 'numeric-duplicate-notices.json').read_bytes(), notices)

    def test_review_cannot_delete_a_numeric_claim(self):
        with TemporaryDirectory() as temp:
            candidate, markdown, ids, _ = self.run_synthesis(review=True, verdict='analysis', temp=temp)
            record = common.load_record(Path(temp) / 'first' / 'numeric-duplicate-notices.json')
        self.assertEqual(candidate['dispositions'][ids[1]]['status'], 'included')
        self.assertEqual(markdown.count('6.5%'), 2)
        self.assertTrue(any(note.startswith('审查指出') and note.count(self.FACT) == 2 for note in record['notes']))

    def test_global_nonnumeric_repeat_is_recorded_without_repair(self):
        text = '机构支持该项目。'
        with TemporaryDirectory() as temp:
            candidate, markdown, ids, requests = self.run_synthesis(audit=True, fact=text, repeated=text, temp=temp)
            record = common.load_record(Path(temp) / 'first' / 'numeric-duplicate-notices.json')
        self.assertEqual(markdown.count(text.rstrip('。')), 2)
        notice = next(row for row in record['notes'] if row.startswith('审查指出'))
        self.assertEqual(notice.count(text), 2)
        self.assertIn('第一组判断', notice)
        self.assertIn('第二组判断', notice)
        self.assertFalse(any(prompt.startswith('Repair only the supplied failing blocks') for prompt, _ in requests))

    def test_unit_review_accepts_other_block_note(self):
        with TemporaryDirectory() as temp:
            self.run_synthesis(review=True, note_review=True, temp=temp)
            record = common.load_record(Path(temp) / 'first' / 'numeric-duplicate-notices.json')
        self.assertTrue(any(note.startswith('\u5ba1\u67e5\u6307\u51fa') and 'review note' in note for note in record['notes']))

    def test_unit_review_nonnumeric_repeat_is_recorded_without_adjudication(self):
        text = '机构支持该项目。'
        with TemporaryDirectory() as temp:
            _, markdown, _, requests = self.run_synthesis(review=True, fact=text, repeated=text, temp=temp)
            record = common.load_record(Path(temp) / 'first' / 'numeric-duplicate-notices.json')
        self.assertEqual(markdown.count(text.rstrip('。')), 2)
        self.assertTrue(any(note.startswith('审查指出') and note.count(text) == 2 for note in record['notes']))
        self.assertFalse(any(prompt.startswith('COLLABORATION main adjudication') for prompt, _ in requests))


if __name__ == "__main__":
    unittest.main()
