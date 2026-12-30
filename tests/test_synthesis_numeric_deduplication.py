"""Numeric duplicate judgments are recorded, never applied to the draft."""
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research_app import host
from research_app.stages.synthesis import context, contracts, deduplicate
import test_synthesis_repair as fixtures


class NumericDeduplicationTests(unittest.TestCase):
    def setUp(self):
        self.eid = fixtures.IDS[0]
        self.proof = {self.eid: dict(fixtures.EVIDENCE[self.eid], value='100', value_literal='100',
                                     unit='GWh', quote='100 GWh')}
        self.drafts = {0: {'blocks': [fixtures.paragraph(
            dict(text='Supply is 100 GWh.', evidence_ids=[self.eid]),
            dict(text='Supply increased to 100 GWh.', evidence_ids=[self.eid]))]}}
        self.titles = {0: 'Supply'}

    def run_pass(self, model, judged=None):
        with TemporaryDirectory() as root:
            ctx = context.SynthesisContext(task={}, evidence=self.proof, books={}, instructions='', payload={},
                                           generate=model, root=Path(root))
            return deduplicate.deduplicate(ctx, self.drafts, self.titles, {} if judged is None else judged)

    def model(self, verdict):
        return lambda prompt, payload: {'verdicts': [dict(pair=row['pair'], verdict=verdict)
                                                     for row in payload['pairs']]}

    def test_redundant_pair_is_recorded_without_changing_draft(self):
        before = deepcopy(self.drafts)
        rows = self.run_pass(self.model('redundant'))
        self.assertEqual(self.drafts, before)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['numbers'], ['100'])
        self.assertEqual(rows[0]['first']['title'], 'Supply')
        self.assertEqual(rows[0]['second']['text'], 'Supply increased to 100 GWh.')

    def test_different_and_analysis_are_not_reported_as_duplicates(self):
        for verdict in ('different', 'analysis'):
            self.assertEqual(self.run_pass(self.model(verdict)), [])

    def test_missing_and_uncertain_verdicts_are_recorded(self):
        self.assertIsNone(self.run_pass(lambda prompt, payload: {'verdicts': []})[0]['verdict'])
        self.assertEqual(self.run_pass(self.model('uncertain'))[0]['verdict'], 'uncertain')

    def test_every_matching_pair_is_asked_once(self):
        self.drafts[0]['blocks'][0]['claims'].append(dict(text='Another 100 GWh.', evidence_ids=[self.eid]))
        requests = []
        def model(prompt, payload):
            self.assertEqual(prompt, contracts.DUPLICATE_PROMPT)
            requests.append(payload)
            return {'verdicts': [dict(pair=p['pair'], verdict='different') for p in payload['pairs']]}
        self.run_pass(model)
        self.assertEqual(len(requests), 1)
        self.assertEqual(len(requests[0]['pairs']), 3)

    def test_prior_verdicts_are_reused(self):
        judged = {}
        self.run_pass(self.model('redundant'), judged)
        self.assertEqual(len(self.run_pass(lambda *args: self.fail('unexpected model call'), judged)), 1)

    def test_identical_text_in_different_sections_gets_independent_verdicts(self):
        self.drafts[1] = deepcopy(self.drafts[0])
        self.titles[1] = 'Other section'
        requests = []
        def model(prompt, payload):
            requests.append(payload)
            return {'verdicts': [dict(pair=row['pair'], verdict='redundant' if row['pair'] == 1 else 'different')
                                 for row in payload['pairs']]}
        rows = self.run_pass(model)
        self.assertEqual(len(requests[0]['pairs']), 6)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['first']['place'][0], 0)
        self.assertEqual(rows[0]['second']['place'][0], 0)
        self.assertEqual({unit['section'] for unit in requests[0]['units']}, {'Supply', 'Other section'})

    def test_changed_context_rejudges_even_with_a_saved_response(self):
        calls, judged = [], {}
        def model(prompt, payload):
            calls.append(payload)
            verdict = 'redundant' if len(calls) == 1 else 'different'
            return {'verdicts': [dict(pair=row['pair'], verdict=verdict) for row in payload['pairs']]}
        with TemporaryDirectory() as root:
            ctx = context.SynthesisContext(task={}, evidence=self.proof, books={}, instructions='', payload={},
                                           generate=model, root=Path(root))
            self.assertEqual(len(deduplicate.deduplicate(ctx, self.drafts, self.titles, judged)), 1)
            self.titles[0] = 'Different context'
            self.assertEqual(deduplicate.deduplicate(ctx, self.drafts, self.titles, judged), [])
        self.assertEqual(len(calls), 2)

    def test_table_rows_remain_unchanged_and_record_headers_and_numbers(self):
        row = dict(cells=['Total', '100'], evidence_ids=[self.eid])
        self.drafts[0]['blocks'].append(dict(kind='table', headers=['Item', 'Value (GWh)'], rows=[row]))
        before = deepcopy(self.drafts)
        rows = self.run_pass(self.model('redundant'))
        self.assertEqual(self.drafts, before)
        self.assertTrue(any('Item：Total' in r['second']['text'] and r['numbers'] == ['100'] for r in rows))

    def test_candidate_preserves_notes_for_the_run_record(self):
        self.drafts[0]['blocks'][0]['claims'][0]['note'] = 'Scope of the number.'
        rows = self.run_pass(self.model('redundant'))
        self.assertEqual(rows[0]['first']['note'], 'Scope of the number.')

    def test_magnitude_conversion_still_pairs_equal_quantities(self):
        self.proof[self.eid].update(value='1', value_literal='1', unit='million', quote='1 million')
        self.drafts[0]['blocks'][0]['claims'][0]['text'] = '1 million'
        self.drafts[0]['blocks'][0]['claims'][1]['text'] = '1000000'
        self.assertEqual(self.run_pass(self.model('redundant'))[0]['numbers'], ['1000000'])

    def test_table_shared_header_magnitude_pairs_with_body(self):
        self.drafts[0]['blocks'] = [fixtures.paragraph(dict(text='预算为73.3千美元。', evidence_ids=[self.eid])),
            dict(kind='table', headers=['支出用途（千美元）', '2024年核定预算'],
                 rows=[dict(cells=['房地改良', '73.3'], evidence_ids=[self.eid])])]
        self.assertEqual(self.run_pass(self.model('redundant'))[0]['numbers'], ['73300.0'])

    def test_table_slash_header_magnitude_pairs_with_body(self):
        self.drafts[0]['blocks'] = [fixtures.paragraph(dict(text='排放量为2713.4万吨。', evidence_ids=[self.eid])),
            dict(kind='table', headers=['排放源', '化学需氧量/万吨'],
                 rows=[dict(cells=['合计', '2713.4'], evidence_ids=[self.eid])])]
        self.assertEqual(self.run_pass(self.model('redundant'))[0]['numbers'], ['27134000.0'])

    def test_shared_magnitude_does_not_scale_percentage_column(self):
        self.drafts[0]['blocks'] = [fixtures.paragraph(dict(text='比例为2.1%。', evidence_ids=[self.eid])),
            dict(kind='table', headers=['项目（千美元）', '占比（%）'],
                 rows=[dict(cells=['其他支出', '2.1'], evidence_ids=[self.eid])])]
        self.assertEqual(self.run_pass(self.model('redundant'))[0]['numbers'], ['2.1'])

    def test_row_unit_pairs_body_and_respects_explicit_column_units(self):
        self.drafts[0]['blocks'] = [fixtures.paragraph(
            dict(text='排放2713.4万吨，比例97.8%。', evidence_ids=[self.eid])),
            dict(kind='table', headers=['指标', '总量', '比例（%）', '数量（吨）', '无量纲（个）', '其他'],
                 rows=[dict(cells=['化学需氧量（万吨）', '2713.4', '97.8', '3', '4', '5吨'],
                            evidence_ids=[self.eid])])]
        found = deduplicate.numbered_units(self.drafts, self.titles, self.proof)
        self.assertEqual(found[1]['numbers'], {Decimal('27134000'), Decimal('97.8'), Decimal('3'), Decimal('4'),
                                               Decimal('5')})
        self.assertEqual(len(deduplicate.candidates(found, self.proof)), 1)

    def test_transport_error_propagates(self):
        def fail(*args):
            raise host.ModelTransportError('quota')
        with self.assertRaises(host.ModelTransportError):
            self.run_pass(fail)


if __name__ == '__main__':
    unittest.main()
