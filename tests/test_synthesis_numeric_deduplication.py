"""Numeric duplicates: program candidates, one model judgement, program deletion."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research_app import host
from research_app.stages.synthesis import context, contracts, deduplicate, patch
import test_synthesis_repair as fixtures


def evidence(number, value='100', unit='GWh', quote=None):
    eid = fixtures.IDS[number]
    return {eid: dict(fixtures.EVIDENCE[eid], quote=quote or f'数值 {value} {unit}', value=value,
                      value_literal=value, unit=unit)}


def sentence(text, *numbers):
    return dict(text=text, evidence_ids=[fixtures.IDS[number] for number in numbers or (0,)])


def table(headers, *rows):
    return dict(kind='table', headers=headers,
                rows=[dict(cells=list(cells), evidence_ids=[fixtures.IDS[number]]) for number, *cells in rows])


class NumericDeduplicationTests(unittest.TestCase):
    def run_pass(self, sections, proof, verdict='redundant', judged=None, reply=None):
        """sections: list of block lists; verdict: the model's answer to every pair."""
        requests = []

        def model(prompt, payload):
            self.assertEqual(prompt, contracts.DUPLICATE_PROMPT)
            requests.append(payload)
            if reply is not None:
                return reply(payload)
            return {'verdicts': [dict(pair=row['pair'], verdict=verdict, replacement=None) for row in payload['pairs']]}

        drafts = {index: {'blocks': blocks} for index, blocks in enumerate(sections)}
        titles = {index: f'章节{index}' for index in drafts}
        with TemporaryDirectory() as root:
            ctx = context.SynthesisContext(task={}, evidence=proof, books={}, instructions='', payload={},
                                           generate=model, root=Path(root))
            deletions, unanswered = deduplicate.deduplicate(ctx, drafts, titles, {} if judged is None else judged)
        revised, refused, _ = patch.delete_duplicates(drafts, deletions, proof)
        return revised, refused, unanswered, requests

    def texts(self, revised):
        return [[patch.claim_sentence(group[position]) for block in draft['blocks']
                 for group, position in patch.claim_slots(block) or ()] for draft in revised.values()]

    def test_a_sentence_is_paired_with_every_place_that_writes_its_number(self):
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), sentence('进口量为100 GWh'), sentence('净进口100 GWh'))]
        _, _, _, requests = self.run_pass([blocks], evidence(0), verdict='different')
        self.assertEqual(len(requests[0]['pairs']), 3)

    def test_the_later_of_two_redundant_sentences_goes(self):
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), sentence('进口量为100 GWh'))]
        revised, refused, _, _ = self.run_pass([blocks], evidence(0))
        self.assertEqual(refused, {})
        self.assertEqual(self.texts(revised), [['进口100 GWh']])

    def test_analysis_and_other_facts_stay(self):
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), sentence('进口100 GWh，高于上年'))]
        for verdict in ('analysis', 'different'):
            revised, _, unanswered, _ = self.run_pass([blocks], evidence(0), verdict=verdict)
            self.assertEqual(len(self.texts(revised)[0]), 2)
            self.assertEqual(unanswered, [])

    def test_text_repeating_a_table_goes_and_several_rows_may_cover_its_numbers(self):
        proof = {**evidence(0, '505.4', '亿元'), **evidence(1, '364.2', '亿元')}
        sections = [[fixtures.paragraph(sentence('2025年投资505.4亿元，其中废气364.2亿元', 0, 1))],
                    [table(['类别', '投资额（亿元）'], (0, '合计', '505.4'), (1, '废气', '364.2'))]]
        revised, refused, _, _ = self.run_pass(sections, proof)
        self.assertIn('2025', refused[0])
        self.assertEqual(self.texts(revised), [['2025年投资505.4亿元，其中废气364.2亿元'], ['合计 505.4', '废气 364.2']])

    def test_a_sentence_using_the_same_fact_for_analysis_keeps_its_numbers(self):
        proof = {**evidence(0, '505.4', '亿元'), **evidence(1, '364.2', '亿元')}
        sections = [[fixtures.paragraph(sentence('投资505.4亿元'))],
                    [fixtures.paragraph(sentence('投资505.4亿元，其中废气364.2亿元', 0, 1))],
                    [fixtures.paragraph(sentence('废气364.2亿元，投向集中', 1))]]

        def reply(payload):
            texts = {unit['id']: unit['text'] for unit in payload['units']}
            return {'verdicts': [dict(pair=row['pair'], replacement=None,
                                      verdict='analysis' if '集中' in texts[row['b']] else 'redundant')
                                 for row in payload['pairs']]}

        revised, refused, _, _ = self.run_pass(sections, proof, reply=reply)
        self.assertEqual(refused, {})
        self.assertEqual(self.texts(revised), [['投资505.4亿元'], [], ['废气364.2亿元，投向集中']])

    def test_a_footnote_neither_pairs_nor_keeps_a_body_sentence(self):
        noted = dict(sentence('预算削减87百万元'), note='修订预算为528百万元')
        blocks = [fixtures.paragraph(noted, sentence('预算下调至528百万元'))]
        revised, _, _, requests = self.run_pass([blocks], evidence(0))
        self.assertEqual((requests, len(self.texts(revised)[0])), ([], 2))
        # The deleted sentence's own note still counts: its number must stand in a kept body.
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), dict(sentence('进口量为100 GWh'), note='出口20 GWh'))]
        revised, refused, _, _ = self.run_pass([blocks], evidence(0))
        self.assertIn('20', refused[0])

    def test_a_number_the_kept_places_lack_keeps_the_sentence(self):
        sections = [[table(['类别', '投资额（亿元）'], (0, '合计', '505.4'))],
                    [fixtures.paragraph(sentence('投资505.4亿元，占比6.0%'))]]
        revised, refused, _, _ = self.run_pass(sections, evidence(0, '505.4', '亿元'))
        self.assertIn('6', refused[0])
        self.assertEqual(len(self.texts(revised)[1]), 1)

    def test_identical_rows_under_other_labels_and_headers_lose_the_later_one(self):
        sections = [[table(['项目（GWh）', '2025年', '年度变化'], (0, '终端消费总量', '275,528', '1.7%'))],
                    [table(['消费项目（GWh）', '2025年', '同比'], (1, '终端用户消费总计', '275,528', '1.7%'))]]
        proof = {**evidence(0, '275,528'), **evidence(1, '275,528', 'MWh')}
        revised, refused, _, _ = self.run_pass(sections, proof)
        self.assertEqual(refused, {})
        self.assertEqual(self.texts(revised), [['终端消费总量 275,528 1.7%'], []])

    def test_a_row_may_be_covered_by_a_table_and_the_text_stating_its_decline(self):
        rows = [table(['期间', '燃料行业用电'], (0, '2025年', '4,332'))]
        prose = [fixtures.paragraph(sentence('燃料行业用电下降7.3%，能源行业下降5.3%', 1))]
        total = [table(['项目', '2025年', '同比'], (2, '燃料工业消费总计', '4,332', '-7.3%'))]
        proof = {**evidence(0, '4,332'), **evidence(1, '-7.3', '%', '-7.3% -5.3%'), **evidence(2, '-7.3', 'per cent')}
        revised, refused, _, _ = self.run_pass([rows + prose, total], proof)
        # Both potential holders are proposed targets, so neither is used to justify deletion in this pass.
        self.assertEqual(self.texts(revised), [['2025年 4,332', '燃料行业用电下降7.3%，能源行业下降5.3%'],
                                               ['燃料工业消费总计 4,332 -7.3%']])
        self.assertIn('5.3', refused[0])

    def test_numbers_match_by_magnitude_and_a_year_is_not_a_quantity(self):
        proof = evidence(0, '1.24', '亿人', '人口1.24亿人')
        blocks = [fixtures.paragraph(sentence('2024年人口1.24亿人'), sentence('人口为124百万人'))]
        revised, refused, _, _ = self.run_pass([blocks], proof)
        self.assertEqual((refused, len(self.texts(revised)[0])), ({}, 1))
        years = [fixtures.paragraph(sentence('2024年进口增加'), sentence('2024年出口下降', 1))]
        self.assertEqual(self.run_pass([years], {**evidence(0), **evidence(1)})[3], [])

    def test_equal_numbers_in_different_units_are_not_compared(self):
        proof = {**evidence(0, '37', '个国家'), **evidence(1, '37', '个政府')}
        blocks = [fixtures.paragraph(sentence('覆盖37个国家'), sentence('资金来自37个政府', 1))]
        self.assertEqual(self.run_pass([blocks], proof)[3], [])

    def test_an_unanswered_pair_is_reported_and_nothing_is_deleted(self):
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), sentence('进口量为100 GWh'))]
        revised, _, unanswered, _ = self.run_pass([blocks], evidence(0), reply=lambda payload: {'verdicts': []})
        self.assertEqual(len(self.texts(revised)[0]), 2)
        self.assertEqual([row[0] for row in unanswered], [(0, 0, 1)])

    def test_an_uncertain_pair_is_reported_and_nothing_is_deleted(self):
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), sentence('进口量为100 GWh'))]
        revised, _, unanswered, _ = self.run_pass([blocks], evidence(0), verdict='uncertain')
        self.assertEqual(len(self.texts(revised)[0]), 2)
        self.assertIn('无法确定', unanswered[0][3])

    def test_an_unreadable_judgement_is_retried_then_left_uncertain(self):
        calls = []
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), sentence('进口量为100 GWh'))]
        _, _, unanswered, _ = self.run_pass([blocks], evidence(0),
                                            reply=lambda payload: calls.append(1) or {'blocks': []})
        self.assertEqual((len(calls), len(unanswered)), (3, 1))

    def test_a_transport_error_pauses_the_run(self):
        def fail(payload):
            raise host.ModelTransportError('quota')
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), sentence('进口量为100 GWh'))]
        with self.assertRaises(host.ModelTransportError):
            self.run_pass([blocks], evidence(0), reply=fail)

    def test_only_pairs_not_judged_before_are_asked_again(self):
        judged = {}
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), sentence('进口100 GWh，高于上年'))]
        self.run_pass([blocks], evidence(0), verdict='analysis', judged=judged)
        self.assertEqual(self.run_pass([blocks], evidence(0), judged=judged)[3], [])
        changed = [fixtures.paragraph(*blocks[0]['claims'], sentence('进口量为100 GWh'))]
        _, _, _, requests = self.run_pass([changed], evidence(0), verdict='different', judged=judged)
        self.assertEqual(len(requests[0]['pairs']), 2)

    def test_partial_rewrite_keeps_judgment_and_unique_number(self):
        proof = {**evidence(0, '100', 'GWh'), **evidence(1, '60', '%')}
        blocks = [fixtures.paragraph(sentence('总量100 GWh'),
                                     sentence('总量100 GWh，其中60%用于运输，超过其余部分', 0, 1))]
        reply = lambda payload: {'verdicts': [dict(pair=1, verdict='redundant', replacement='其中60%用于运输，超过其余部分')]}
        revised, refused, _, _ = self.run_pass([blocks], proof, reply=reply)
        self.assertEqual(refused, {})
        self.assertEqual(self.texts(revised)[0][1], '其中60%用于运输，超过其余部分')

    def test_partial_rewrite_rejects_new_number(self):
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), sentence('进口100 GWh，高于上年'))]
        reply = lambda payload: {'verdicts': [dict(pair=1, verdict='redundant', replacement='进口101 GWh，高于上年')]}
        revised, refused, _, _ = self.run_pass([blocks], evidence(0), reply=reply)
        self.assertEqual(len(self.texts(revised)[0]), 2)
        self.assertIn(0, refused)

    def test_rewrite_cannot_introduce_an_evidence_id(self):
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), sentence('进口100 GWh，高于上年'))]
        reply = lambda payload: {'verdicts': [dict(pair=1, verdict='redundant',
                                                    replacement=f'高于上年 [{fixtures.IDS[1]}]')]}
        revised, refused, _, _ = self.run_pass([blocks], evidence(0), reply=reply)
        self.assertIn(0, refused)
        self.assertEqual(self.texts(revised)[0][1], '进口100 GWh，高于上年')

    def test_deletion_cannot_rely_on_a_place_also_proposed_for_change(self):
        blocks = [fixtures.paragraph(sentence('进口100 GWh'), sentence('进口量100 GWh'), sentence('进口100 GWh'))]
        revised, _, _, _ = self.run_pass([blocks], evidence(0))
        self.assertEqual(self.texts(revised), [['进口100 GWh']])


if __name__ == '__main__':
    unittest.main()
