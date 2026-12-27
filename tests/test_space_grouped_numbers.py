"""Regression cases for numbers printed with space grouping."""
import unittest

from research_core import validate
from research_core.document import attribution, values
from research_app.stages.extraction import contracts, protocol


class SpaceGroupedNumbers(unittest.TestCase):
    def test_space_variants_ranges_and_signs(self):
        for separator in (' ', '\u00a0', '\u202f', '\u2009'):
            for literal in (f'6{separator}550', f'-5{separator}482.4',
                            f'+6{separator}550–7{separator}100%', f'65{separator}455{separator}100'):
                with self.subTest(literal=literal):
                    chunk = dict(kind='paragraph', text='Total: ' + literal)
                    self.assertEqual([token for _, _, token in validate.numeric_spans(chunk)], [literal])

    def test_two_readings_cover_the_same_printed_occurrence(self):
        chunk = dict(chunk_id='x', kind='paragraph', text='Values: 100 200')
        spans = validate.numeric_spans(chunk)
        self.assertEqual([v for _, _, v in spans], ['100 200'])
        for evidence in ([dict(id='one', chunk_id='x', value='100200', value_start=8, value_literal='100 200')],
                         [dict(id='a', chunk_id='x', value='100', value_start=8, value_literal='100'),
                          dict(id='b', chunk_id='x', value='200', value_start=12, value_literal='200')]):
            self.assertTrue(validate.number_candidates([chunk], evidence)[0]['evidence_ids'])

    def test_numeric_check_accepts_both_ordinary_space_readings_but_not_split_hard_spaces(self):
        for separator in (' ', '\u00a0', '\u202f', '\u2009'):
            text = 'Value: 100' + separator + '200'
            def issues(literal, value, start):
                found = []
                validate.check_numeric(dict(value=value, value_literal=literal, value_start=start, unit='unknown'),
                                       text, 0, len(text), found.append, 'paragraph')
                return found
            self.assertEqual(issues('100' + separator + '200', '100200', 7), [])
            for literal, start in (('100', 7), ('200', 11)):
                self.assertEqual(bool(issues(literal, literal, start)), separator != ' ')

    def test_year_and_cell_boundaries(self):
        chunk = dict(kind='csv_row', text='2024,100,200')
        self.assertNotIn('2024 100', [v for _, _, v in validate.numeric_spans(chunk)])
        self.assertEqual([v for _, _, v in validate.numeric_spans(dict(kind='paragraph', text='On 2024-01-03 output was 100.'))], ['100'])
        found = []
        validate.check_numeric(dict(value='6', value_literal='6', value_start=2, unit='unknown'),
                               'x,6 550,y', 0, 9, found.append, 'csv_row')
        self.assertIn('partial numeric token', found)

    def test_page_and_identifier_numbers_are_not_joined(self):
        for text in ('Page 1 200', 'No. 12 345', '第1 200页'):
            with self.subTest(text=text):
                tokens = [token for _, _, token in validate.numeric_spans(dict(kind='paragraph', text=text))]
                self.assertFalse(any(' ' in token for token in tokens))

    def test_model_reading_is_preserved_during_number_id_expansion(self):
        text = 'Values: 100 200'
        token = dict(chunk_id='x', start=8, token='100 200')
        excerpt = dict(block='1', start=0, quote=text)
        def expand(literal=None, value=None):
            details = [] if literal is None else [dict(field='value_literal', value=literal), dict(field='value', value=value)]
            return protocol.expand_atom(dict(source_id='n1', claim='Value', subjects=['x'], **{'class': 't1'},
                                             why='printed', details=details),
                                        anchor_sources={'n1': excerpt}, compact={'target': {'1': {}}}, excerpts={},
                                        numeric_tokens={'n1': token}, original_ids={'1': 'x'}, short_ids={'x': '1'},
                                        source_blocks={'x': dict(text=text, kind='paragraph')})
        self.assertEqual(expand()['value'], '100 200')
        self.assertEqual((expand('100', '100')['value'], expand('100', '100')['value_start']), ('100', 8))
        self.assertEqual((expand('200', '200')['value'], expand('200', '200')['value_start']), ('200', 12))

    def test_numeric_repair_schema_allows_two_claims_for_ambiguous_number(self):
        token = {'n1': dict(chunk_id='x', token='100 200', start=0)}
        schema = contracts.compact_extraction_schema({'1': {}}, token, excerpts={}, numeric_only=['1'])
        alternatives = schema['properties']['numbers']['properties']['n1']['anyOf']
        self.assertTrue(any(option.get('type') == 'array' for option in alternatives))

    def test_cited_source_supports_ungrouped_and_comma_forms(self):
        row = dict(quote='Output: 6 550 tonnes.', value_literal='6 550', value='6 550', relation_anchors=[])
        for text in ('Output was 6550 tonnes.', 'Output was 6,550 tonnes.'):
            attribution.validate_claim_support(text, ['e'], {'e': row}, 'claim')
            self.assertTrue(values.value_pattern(row).search(text))

    def test_unicode_minus_remains_matchable(self):
        pattern = values.value_pattern(dict(value_literal='−5%'))
        self.assertTrue(pattern.search('−5%'))
        self.assertTrue(pattern.search('-5%'))


if __name__ == '__main__':
    unittest.main()
