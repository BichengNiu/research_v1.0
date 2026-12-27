import unittest
from copy import deepcopy
from pathlib import Path

from research_app.stages.synthesis import context, deduplicate, draft, pipeline
import test_synthesis_repair as fixtures
import test_synthesize as synthesis


class NumericDeduplicationTests(unittest.TestCase):
    def evidence(self, quote='进口100 GWh', value='100'):
        eid = fixtures.IDS[0]
        return {eid: dict(fixtures.EVIDENCE[eid], quote=quote, value=value, value_literal=value, unit='GWh')}

    def test_identical_repeated_sentence_is_scheduled_and_new_number_is_uncertain(self):
        eid = fixtures.IDS[0]
        claim = {'text': '进口100 GWh', 'evidence_ids': [eid]}
        extra = {'text': '进口100 GWh，出口20 GWh', 'evidence_ids': [eid]}
        drafts = {0: {'blocks': [fixtures.paragraph(claim, dict(claim), extra)]}}
        deletions, unsure = deduplicate.candidates(drafts, self.evidence())
        self.assertEqual([(row['block'], row['claim']) for row in deletions], [(0, 1)])
        self.assertEqual(unsure[0][0], (0, 0, 2))

    def test_same_number_from_different_unconfirmed_evidence_is_not_deleted(self):
        first = {'text': '进口100 GWh', 'evidence_ids': [fixtures.IDS[0]]}
        second = {'text': '出口100 GWh', 'evidence_ids': [fixtures.IDS[1]]}
        deletions, unsure = deduplicate.candidates({0: {'blocks': [fixtures.paragraph(first, second)]}}, fixtures.EVIDENCE)
        self.assertFalse(deletions)
        self.assertEqual(unsure[0][0], (0, 0, 1))

    def test_table_analysis_is_uncertain_and_not_deleted(self):
        eid = fixtures.IDS[0]
        table = {'kind': 'table', 'headers': ['指标', '数值'],
                 'rows': [{'cells': ['进口', '100 GWh'], 'evidence_ids': [eid]}]}
        analysis = {'text': '进口100 GWh，显示供应压力上升', 'evidence_ids': [eid]}
        deletions, unsure = deduplicate.candidates({0: {'blocks': [table, fixtures.paragraph(analysis)]}}, self.evidence())
        self.assertFalse(deletions)
        self.assertEqual(unsure[0][0], (0, 1, 0))

    def test_identical_table_rows_delete_the_later_row(self):
        eid = fixtures.IDS[0]
        table = {'kind': 'table', 'headers': ['指标', '数值'],
                 'rows': [{'cells': ['进口', '100 GWh'], 'evidence_ids': [eid]}]}
        deletions, _ = deduplicate.candidates({0: {'blocks': [table, table]}}, self.evidence())
        self.assertEqual((deletions[0]['block'], deletions[0]['claim']), (1, 0))

    def test_applied_deletion_records_both_texts_and_locations(self):
        eid = fixtures.IDS[0]
        evidence = {eid: dict(fixtures.EVIDENCE[eid], value='0', value_literal='0')}
        part = {'blocks': [fixtures.paragraph(fixtures.claim(0), fixtures.claim(0))]}
        candidate, markdown, normalized, *_ = draft.validate_draft(part, evidence, synthesis.TASK, fixtures.BOOKS,
                                                                   section_title='测试')
        sections = [{'candidate': candidate, 'markdown': markdown, 'draft': normalized}]
        ctx = context.SynthesisContext(task=synthesis.TASK, evidence=evidence, books=fixtures.BOOKS,
                                       instructions='', payload={}, generate=None, root=Path('.'))
        outline = {'title': '测试', 'sections': [{'title': '测试'}]}
        merged = pipeline.merged_validation(ctx, sections, outline)
        proposals, _ = deduplicate.candidates({0: normalized}, evidence)
        notices = []
        revised, _, deleted, _ = pipeline.apply_deletions(ctx, outline, sections, merged, proposals, notices)
        self.assertEqual(deleted, {(0, 0, 1)})
        self.assertEqual(len(revised[0]['draft']['blocks'][0]['claims']), 1)
        self.assertIn('删重：', notices[0])
        self.assertIn('保留第 1 节块 1 项 1', notices[0])
        self.assertEqual(notices[0].count(fixtures.claim(0)['text']), 2)

    def test_repeated_value_in_one_quote_does_not_delete_distinct_facts(self):
        eid = fixtures.IDS[0]
        claims = [dict(text=text, evidence_ids=[eid]) for text in ('进口100 GWh', '出口100 GWh')]
        deletions, unsure = deduplicate.candidates(
            {0: {'blocks': [fixtures.paragraph(*claims)]}}, self.evidence('进口100 GWh，出口100 GWh'))
        self.assertFalse(deletions)
        self.assertEqual(unsure[0][0], (0, 0, 1))

    def test_same_registered_unique_value_in_paraphrases_is_deleted(self):
        eid = fixtures.IDS[0]
        claims = [dict(text=text, evidence_ids=[eid]) for text in ('进口100 GWh', '进口量为100 GWh')]
        deletions, unsure = deduplicate.candidates(
            {0: {'blocks': [fixtures.paragraph(*claims)]}}, self.evidence())
        self.assertEqual(deletions[0]['claim'], 1)
        self.assertFalse(unsure)


if __name__ == '__main__':
    unittest.main()
