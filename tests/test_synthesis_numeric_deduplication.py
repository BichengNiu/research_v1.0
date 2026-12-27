import unittest
from copy import deepcopy
from pathlib import Path

from research_app.stages.synthesis import context, deduplicate, draft, patch, pipeline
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

    def candidates(self, claims, evidence):
        return deduplicate.candidates({0: {'blocks': [fixtures.paragraph(*claims)]}}, evidence)

    def test_a_year_is_a_date_and_does_not_block_or_trigger_deletion(self):
        eid = fixtures.IDS[0]
        claim = {'text': '2024年进口100 GWh', 'evidence_ids': [eid]}
        deletions, unsure = self.candidates([claim, dict(claim)], self.evidence('2024年进口100 GWh'))
        self.assertEqual(deletions[0]['claim'], 1)
        self.assertFalse(unsure)
        other = [{'text': '2024年进口增加', 'evidence_ids': [eid]},
                 {'text': '2024年出口下降', 'evidence_ids': [fixtures.IDS[1]]}]
        self.assertEqual(self.candidates(other, {**self.evidence(), fixtures.IDS[1]: fixtures.EVIDENCE[fixtures.IDS[1]]}),
                         ([], []))
        later = {'text': '2025年进口100 GWh', 'evidence_ids': [eid]}
        deletions, unsure = self.candidates([claim, later], self.evidence('2024年进口100 GWh'))
        self.assertFalse(deletions)
        self.assertEqual(unsure[0][0], (0, 0, 1))

    def test_a_magnitude_conversion_of_the_registered_value_is_the_same_fact(self):
        eid = fixtures.IDS[0]
        evidence = {eid: dict(fixtures.EVIDENCE[eid], quote='人口1.24亿人', value='1.24', value_literal='1.24亿',
                              unit='亿人')}
        claims = [dict(text=text, evidence_ids=[eid]) for text in ('人口1.24亿人', '人口为124百万人')]
        deletions, unsure = self.candidates(claims, evidence)
        self.assertEqual(deletions[0]['claim'], 1)
        revised, refused, _ = patch.delete_duplicates({0: {'blocks': [fixtures.paragraph(*claims)]}},
                                                      [dict(row, section=0) for row in deletions])
        self.assertEqual(refused, {})
        self.assertEqual(len(revised[0]['blocks'][0]['claims']), 1)

    def test_a_sentence_keeps_a_second_fact_with_the_same_number(self):
        evidence = {fixtures.IDS[0]: dict(self.evidence()[fixtures.IDS[0]]),
                    fixtures.IDS[1]: dict(fixtures.EVIDENCE[fixtures.IDS[1]], quote='出口100 GWh', value='100',
                                          value_literal='100', unit='GWh')}
        claims = [dict(text='进口100 GWh', evidence_ids=[fixtures.IDS[0]]),
                  dict(text='进口100 GWh，出口100 GWh', evidence_ids=list(fixtures.IDS[:2]))]
        deletions, unsure = self.candidates(claims, evidence)
        self.assertFalse(deletions)
        self.assertEqual(unsure[0][0], (0, 0, 1))

    def test_equal_numbers_in_different_units_are_not_compared(self):
        evidence = {fixtures.IDS[0]: dict(fixtures.EVIDENCE[fixtures.IDS[0]], quote='37个国家', value='37',
                                          value_literal='37', unit='个国家'),
                    fixtures.IDS[1]: dict(fixtures.EVIDENCE[fixtures.IDS[1]], quote='37个政府', value='37',
                                          value_literal='37', unit='个政府')}
        claims = [dict(text='覆盖37个国家', evidence_ids=[fixtures.IDS[0]]),
                  dict(text='资金来自37个政府', evidence_ids=[fixtures.IDS[1]])]
        self.assertEqual(self.candidates(claims, evidence), ([], []))

    def test_a_clause_without_a_quantity_is_not_deleted(self):
        eid = fixtures.IDS[0]
        claims = [dict(text=text, evidence_ids=[eid]) for text in ('进口100 GWh', '进口100 GWh，显示供应压力上升')]
        deletions, unsure = self.candidates(claims, self.evidence())
        self.assertFalse(deletions)
        self.assertEqual(unsure[0][0], (0, 0, 1))


if __name__ == '__main__':
    unittest.main()
