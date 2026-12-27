"""Regression cases for numbers printed with space grouping."""
import unittest
from itertools import product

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

    def test_width_sign_decimal_group_and_percent_variants(self):
        def render(width, sign, decimal, grouping, percent):
            digits = '1234' if grouping == '' else '1' + grouping + '234'
            digits += decimal + '5'
            if width:
                digits = digits.translate(str.maketrans('0123456789', '０１２３４５６７８９'))
            return sign + digits + percent

        for signs in (('',), ('+', '＋'), ('-', '−', '－')):
            forms = [render(*args) for args in product((False, True), signs, ('.', '．'),
                                                        ('', ',', '，', ' ', '\u00a0', '\u202f', '\u2009'),
                                                        ('%', '％'))]
            for literal in forms:
                with self.subTest(literal=literal):
                    pattern = values.value_pattern(dict(value_literal=literal))
                    for form in forms:
                        match = pattern.search('前' + form + '后')
                        self.assertIsNotNone(match, form)
                        self.assertEqual(match.span(), (1, 1 + len(form)))

    def test_numeric_boundaries_include_fullwidth_forms(self):
        pattern = values.value_pattern(dict(value_literal='5%'))
        for text in ('15%', '１５％', '－5%', '2.5%', '２．５％'):
            with self.subTest(text=text):
                self.assertIsNone(pattern.search(text))
        self.assertIsNone(values.value_pattern(dict(value_literal='5')).search('5．3'))
        for text in ('5,000', '５，０００', '15,005', '5\u00a0000', '5\u202f000', '5\u2009000'):
            with self.subTest(text=text):
                self.assertIsNone(values.value_pattern(dict(value_literal='5')).search(text))
        self.assertIsNotNone(pattern.search('2026,5%'))
        self.assertIsNone(values.value_pattern(dict(value_literal='500')).search('1,500'))

    def test_literal_matches_itself_including_fullwidth_forms(self):
        for literal in ('５％', '５%', '１２．５％', '１，２３４', '－５％', '−5%'):
            with self.subTest(literal=literal):
                match = values.value_pattern(dict(value_literal=literal)).fullmatch(literal)
                self.assertIsNotNone(match)

    def test_match_offsets_refer_to_original_text(self):
        text = '㍿：５％'
        match, = values.stated_values(text, dict(value_literal='5%', unit='%'))
        self.assertEqual((match.span(), text[match.start():match.end()]), ((2, 4), '５％'))

    def test_citations_accept_fullwidth_numeric_forms(self):
        for literal, text in (('５％', '5%'), ('１２．５％', '12.5%'),
                              ('１，２３４', '1,234'), ('－５％', '-5%')):
            with self.subTest(literal=literal):
                row = dict(quote=literal, value_literal=literal, value=literal.rstrip('%％'),
                           unit='%' if literal.endswith(('%', '％')) else 'unknown', relation_anchors=[])
                attribution.validate_claim_support(text, ['e'], {'e': row}, 'claim')
                self.assertTrue(values.stated_values(text, row))

    def test_sibling_citation_uses_equivalent_printed_number(self):
        quote = 'Output was ４％ and balance was －５％.'
        base = dict(source='source', location='line 1', quote_start=0, quote=quote,
                    original_institution='Issuer', reference_period='unknown', geography='unknown',
                    relation_anchors=[], unit='%')
        evidence = {'a': dict(base, indicator='output', value='4', value_literal='４％'),
                    'b': dict(base, indicator='balance', value='-5', value_literal='－５％')}
        claim = dict(evidence_ids=['a'])
        statement = 'Output was 4% and balance was -5%.'
        values.cite_quoted_values(claim, statement, evidence)
        self.assertEqual(claim['evidence_ids'], ['a', 'b'])
        attribution.validate_claim_support(statement, claim['evidence_ids'], evidence, 'claim')


if __name__ == '__main__':
    unittest.main()
