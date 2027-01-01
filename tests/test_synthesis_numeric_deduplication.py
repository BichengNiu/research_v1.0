"""Numeric duplicate judgments are recorded, never applied to the draft."""
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app import host
from research_app.stages.synthesis import context, contracts, deduplicate, pipeline, wire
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

    def test_partial_verdict_is_recorded_without_removing_unique_fields(self):
        self.drafts[0]['blocks'] = [
            dict(kind='table', headers=['Category', 'Value (GWh)', 'Share (%)'],
                 rows=[dict(cells=['Project', '100', '30'], evidence_ids=[self.eid])]),
            dict(kind='table', headers=['Field', 'Value (GWh)', 'Share (%)'],
                 rows=[dict(cells=['Total', '100', '—'], evidence_ids=[self.eid])])]
        before = deepcopy(self.drafts)
        with TemporaryDirectory() as root:
            ctx = context.SynthesisContext(task={}, evidence=self.proof, books={}, instructions='', payload={},
                                           generate=self.model('partial'), root=Path(root))
            notices = []
            pipeline.record_duplicates(ctx, {'sections': [{'title': 'Supply'}]},
                                       [{'draft': self.drafts[0]}], {}, notices)
        self.assertEqual(self.drafts, before)
        self.assertIn('模型判为部分重复', notices[0])
        self.assertIn('Share (%)：30', notices[0])
        self.assertIn('Share (%)：—', notices[0])

    def test_equal_numbers_with_different_evidence_remain_model_decision(self):
        second = fixtures.IDS[1]
        self.proof[self.eid]['summary'] = 'Country A, 2024'
        self.proof[second] = dict(self.proof[self.eid], id=second, summary='Country B, 2025')
        self.drafts[0]['blocks'][0]['claims'][1]['evidence_ids'] = [second]
        def model(prompt, payload):
            self.assertEqual({row['summary'] for row in payload['evidence'].values()},
                             {'Country A, 2024', 'Country B, 2025'})
            return {'verdicts': [dict(pair=1, verdict='different')]}
        self.assertEqual(self.run_pass(model), [])

    def test_missing_and_uncertain_verdicts_are_recorded(self):
        self.assertIsNone(self.run_pass(lambda prompt, payload: {'verdicts': []})[0]['verdict'])
        self.assertEqual(self.run_pass(self.model('uncertain'))[0]['verdict'], 'uncertain')

    def test_conflicting_verdicts_for_one_pair_are_uncertain_not_overwritten(self):
        for verdicts in (('redundant', 'different'), ('different', 'redundant'), ('different', 'analysis')):
            rows = self.run_pass(lambda prompt, payload: {'verdicts': [dict(pair=1, verdict=v) for v in verdicts]})
            self.assertEqual([row['verdict'] for row in rows], ['uncertain'])

    def test_only_complete_judgements_of_the_same_model_are_reused(self):
        calls = []
        def model(identity, verdicts):
            def generate(prompt, payload):
                calls.append(identity)
                return verdicts
            generate.execution_identity = identity
            return generate
        complete = {'verdicts': [dict(pair=1, verdict='redundant')]}
        with TemporaryDirectory() as root:
            def run(identity, response):
                ctx = context.SynthesisContext(task={}, evidence=self.proof, books={}, instructions='',
                                               payload={}, generate=model(identity, response), root=Path(root))
                return [row['verdict'] for row in deduplicate.deduplicate(ctx, self.drafts, self.titles, {})]
            self.assertEqual(run('a', {'bad': 1}), [None])
            self.assertEqual(run('a', {'verdicts': []}), [None])
            self.assertEqual(run('a', complete), ['redundant'])
            seen = len(calls)
            self.assertEqual(run('a', {'bad': 1}), ['redundant'])
            self.assertEqual(len(calls), seen)
            run('b', complete)
            self.assertEqual(calls[-1], 'b')

    def test_transport_failure_is_not_recorded_as_a_judgement(self):
        def model(prompt, payload):
            raise host.ModelTransportError('quota')
        with TemporaryDirectory() as root:
            ctx = context.SynthesisContext(task={}, evidence=self.proof, books={}, instructions='', payload={},
                                           generate=model, root=Path(root))
            with self.assertRaises(host.ModelTransportError):
                deduplicate.deduplicate(ctx, self.drafts, self.titles, {})
            self.assertEqual(list(Path(root).glob('duplicate-*.json')), [])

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

    def test_cited_evidence_is_linked_to_each_unit_and_wire_ids(self):
        second, unrelated = fixtures.IDS[1:3]
        self.proof[self.eid].update(report_title='First source', summary='First scope', location='page 8',
                                    relation_anchors=[dict(quote='First table title', chunk_id='C1')])
        self.proof[second] = dict(self.proof[self.eid], id=second, report_title='Second source',
                                  summary='Second scope', location='page 9', quote='Original table total',
                                  relation_anchors=[dict(quote='Second table title', chunk_id='C2')])
        self.proof[unrelated] = dict(self.proof[second], id=unrelated, quote='Unrelated')
        self.drafts[0]['blocks'][0]['claims'][1]['evidence_ids'] = [second]
        observed = []
        def model(prompt, payload):
            def transport(_, shown):
                observed.append(shown)
                return {'verdicts': [dict(pair=1, verdict='redundant')]}
            return wire.compact_synthesis_call(prompt, payload, generate=transport)
        self.run_pass(model)
        sent = observed[0]
        first_id, = sent['units'][0]['evidence_ids']
        second_id, = sent['units'][1]['evidence_ids']
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(set(sent['evidence']), {first_id, second_id})
        self.assertEqual(sent['evidence'][first_id]['report_title'], 'First source')
        self.assertEqual(sent['evidence'][second_id]['location'], 'page 9')
        self.assertEqual(sent['evidence'][second_id]['summary'], 'Second scope')
        self.assertEqual(sent['evidence'][second_id]['quote'], 'Original table total')
        self.assertEqual(sent['evidence'][second_id]['relation_anchors'][0]['quote'], 'Second table title')
        self.assertNotIn('Unrelated', str(sent))

    def test_evidence_change_rejudges_even_with_same_unit_and_saved_cache(self):
        calls, judged = [], {}
        def model(prompt, payload):
            calls.append(payload)
            return {'verdicts': [dict(pair=1, verdict='redundant' if len(calls) == 1 else 'different')]}
        with TemporaryDirectory() as root:
            ctx = context.SynthesisContext(task={}, evidence=self.proof, books={}, instructions='', payload={},
                                           generate=model, root=Path(root))
            self.assertEqual(len(deduplicate.deduplicate(ctx, self.drafts, self.titles, judged)), 1)
            self.proof[self.eid]['quote'] = 'Revised source context for 100 GWh'
            self.assertEqual(deduplicate.deduplicate(ctx, self.drafts, self.titles, judged), [])
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0]['evidence'][self.eid]['quote'], calls[1]['evidence'][self.eid]['quote'])

    def test_batches_count_evidence_and_preserve_all_pair_associations(self):
        for number, key in enumerate(fixtures.IDS):
            self.proof[key] = dict(self.proof[self.eid], id=key, quote=str(number) * 1300)
        self.drafts[0]['blocks'][0]['claims'] = [dict(text='100 GWh', evidence_ids=[key]) for key in fixtures.IDS]
        found = deduplicate.numbered_units(self.drafts, self.titles, self.proof)
        pairs = deduplicate.candidates(found, self.proof)
        with patch.object(contracts, 'SYNTHESIS_INPUT_BYTES', 10000):
            batches = list(deduplicate.batches(found, pairs, self.proof, contracts.DUPLICATE_PROMPT))
            self.assertGreater(len(batches), 1)
            self.assertEqual([pair for batch in batches for pair in batch], pairs)
            for batch in batches:
                payload = deduplicate.request(found, batch, self.proof)
                self.assertLessEqual(deduplicate.request_size(contracts.DUPLICATE_PROMPT, payload), 10000)
                self.assertEqual(set(payload['evidence']), {eid for u in payload['units'] for eid in u['evidence_ids']})

    def test_oversized_single_pair_is_disclosed_without_a_call(self):
        self.proof[self.eid]['quote'] = 'x' * 9000
        with patch.object(contracts, 'SYNTHESIS_INPUT_BYTES', 8000):
            rows = self.run_pass(lambda *args: self.fail('oversized pair must not call AI'))
        self.assertEqual(rows[0]['verdict'], 'oversized')
        with TemporaryDirectory() as root, patch.object(contracts, 'SYNTHESIS_INPUT_BYTES', 8000):
            ctx = context.SynthesisContext(task={}, evidence=self.proof, books={}, instructions='', payload={},
                                           generate=lambda *args: self.fail('unexpected call'), root=Path(root))
            notices = []
            pipeline.record_duplicates(ctx, {'sections': [{'title': 'Supply'}]},
                                       [{'draft': self.drafts[0]}], {}, notices)
        self.assertIn('证据超出单次判断容量，未送交 AI', notices[0])

    def test_oversized_pair_does_not_prevent_other_pair_from_being_judged(self):
        second, third = fixtures.IDS[1:3]
        self.proof[second] = dict(self.proof[self.eid], id=second)
        self.proof[third] = dict(self.proof[self.eid], id=third)
        self.proof[self.eid]['quote'] = 'x' * 9000
        self.drafts[0]['blocks'][0]['claims'] = [dict(text='100 GWh', evidence_ids=[key])
                                                for key in (self.eid, second, third)]
        requests = []
        def model(prompt, payload):
            requests.append(payload)
            return {'verdicts': [dict(pair=1, verdict='partial')]}
        with patch.object(contracts, 'SYNTHESIS_INPUT_BYTES', 8000):
            rows = self.run_pass(model)
        self.assertEqual([row['verdict'] for row in rows], ['oversized', 'oversized', 'partial'])
        self.assertEqual(len(requests), 1)
        self.assertEqual(len(requests[0]['pairs']), 1)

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
