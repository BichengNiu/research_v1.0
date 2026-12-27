import unittest

from research_core.document.attribution import validate_claim_support
from research_core.document.calculation import calculate
from research_core.document.compose import compile_block


class NumericContractTests(unittest.TestCase):
    def test_task_year_does_not_support_a_different_evidence_year(self):
        evidence = {'e': {'quote': '2024年人口100万人', 'value_literal': '100', 'unit': '万人'}}
        with self.assertRaisesRegex(ValueError, 'unsupported numbers.*2025'):
            validate_claim_support('2025年人口100万人', ['e'], evidence, 'claim')

    def test_title_year_supports_a_year_when_quote_has_none(self):
        evidence = {'e': {'quote': '人口100万人', 'value_literal': '100', 'unit': '万人',
                          'report_title': '2024年报告'}}
        validate_claim_support('2024年人口100万人', ['e'], evidence, 'claim')

    def test_cited_title_year_is_also_available_with_evidence_year(self):
        evidence = {'e': {'quote': '2024年人口100万人', 'value_literal': '100', 'unit': '万人',
                          'report_title': '2025年报告'}}
        validate_claim_support('2025年报告称2024年人口100万人', ['e'], evidence, 'claim')

    def test_exact_scale_conversion_and_no_rounding(self):
        evidence = {'e': {'quote': 'Population: 124', 'value_literal': '124', 'unit': 'million people'}}
        validate_claim_support('人口1.24亿人', ['e'], evidence, 'claim')
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support('人口1.2亿人', ['e'], evidence, 'claim')
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support('人口124人', ['e'], evidence, 'claim')

    def test_signed_values_must_match_the_printed_sign(self):
        evidence = {'e': {'quote': '变动为-4.7%', 'value_literal': '-4.7%', 'unit': '%'}}
        validate_claim_support('变动为-4.7%', ['e'], evidence, 'claim')
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support('变动为4.7%', ['e'], evidence, 'claim')

    def test_explicit_subtraction_uses_cited_operands_and_preserves_precision(self):
        evidence = {'a': {'quote': '进口 43,733.0 GWh', 'value_literal': '43,733.0', 'unit': 'GWh'},
                    'b': {'quote': '出口 10,325.0 GWh', 'value_literal': '10,325.0', 'unit': 'GWh'}}
        formula = {'operator': '-', 'operands': [{'evidence_id': 'a'}, {'evidence_id': 'b'}]}
        self.assertEqual(calculate(formula, {'a', 'b'}, evidence), '33408.0')
        with self.assertRaisesRegex(ValueError, 'cited'):
            calculate(formula, {'a'}, evidence)
        evidence['b']['unit'] = 'MWh'
        with self.assertRaisesRegex(ValueError, 'units differ'):
            calculate(formula, {'a', 'b'}, evidence)
        evidence['b']['unit'] = 'GWh'
        evidence['b']['quote'] = '出口未公布'
        with self.assertRaisesRegex(ValueError, 'absent'):
            calculate(formula, {'a', 'b'}, evidence)
        evidence['b']['quote'] = '出口 10,325.0'
        evidence['a']['unit'] = evidence['b']['unit'] = '%'
        with self.assertRaisesRegex(ValueError, 'ratio'):
            calculate(formula, {'a', 'b'}, evidence)

    def test_calculated_cell_is_printed_and_carried_to_validation(self):
        a, b = 'E' + '1' * 24, 'E' + '2' * 24
        evidence = {a: {'quote': '进口 43,733 GWh', 'value_literal': '43,733', 'unit': 'GWh'},
                    b: {'quote': '出口 10,325 GWh', 'value_literal': '10,325', 'unit': 'GWh'}}
        for row in evidence.values():
            row.update(source='sources/table.txt', location='table')
        formula = {'operator': '-', 'operands': [{'evidence_id': a}, {'evidence_id': b}]}
        row = {'cells': ['43,733', '10,325', {'calculation': formula}], 'evidence_ids': [a, b]}
        units = []
        text = compile_block({'kind': 'table', 'headers': ['进口', '出口', '计算所得净进口'], 'rows': [row]},
                             evidence, True, units, [])
        self.assertIn('33408', text)
        self.assertEqual(units[0]['calculations'], [formula])
        validate_claim_support(units[0]['statement'], [a, b], evidence, 'claim', calculations=[formula])
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support(units[0]['statement'], [a, b], evidence, 'claim')


if __name__ == '__main__':
    unittest.main()
