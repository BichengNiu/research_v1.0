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

    def test_a_unit_stated_after_the_currency_scales_and_a_table_cell_may_print_the_bare_value(self):
        evidence = {'e': {'quote': 'Total | 7 187 | 811.4', 'value_literal': '7 187', 'unit': 'USD million'}}
        validate_claim_support('总支出71.87亿美元', ['e'], evidence, 'claim')
        validate_claim_support('总支出\t7 187\t811.4', ['e'], evidence, 'claim')
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support('总支出7187美元', ['e'], evidence, 'claim')

    def test_a_table_cell_may_print_the_bare_value_of_a_literal_that_carries_its_magnitude(self):
        evidence = {'e': {'quote': '氮氧化物排放量为823.4万吨', 'value_literal': '823.4万吨', 'unit': '万吨'}}
        validate_claim_support('氮氧化物\t823.4', ['e'], evidence, 'row')
        for text in ('氮氧化物排放823.4吨', '氮氧化物\t82.34'):
            with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
                validate_claim_support(text, ['e'], evidence, 'row')

    def test_adjacent_table_cells_are_separate_numbers(self):
        a = 'E' + '1' * 24
        evidence = {a: {'quote': 'IRA | 98 | 672', 'value_literal': '98', 'unit': 'USD million'}}
        units = []
        compile_block({'kind': 'table', 'headers': ['项目', '应急', '软性'],
                       'rows': [{'cells': ['资金', '98', '672'], 'evidence_ids': [a]}]}, evidence, True, units, [])
        validate_claim_support(units[0]['statement'], [a], evidence, 'claim')

    def test_spelled_numbers_months_and_accounting_negatives_are_printed_numbers(self):
        evidence = {'e': {'quote': 'Fifty-nine initiatives and ten projects; in June the fund fell (87.1)',
                          'unit': 'USD million'}}
        validate_claim_support('59项举措、10个项目', ['e'], evidence, 'claim')
        validate_claim_support('6月下降87.1', ['e'], evidence, 'claim')
        validate_claim_support('变动为-87.1', ['e'], evidence, 'claim')
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support('6个项目', ['e'], evidence, 'claim')

    def test_a_decline_may_be_written_unsigned(self):
        evidence = {'e': {'quote': 'Losses,-7.2', 'value_literal': '-7.2', 'unit': '%'},
                    'f': {'quote': '产量下降15%', 'value_literal': '下降15%', 'value': -15, 'unit': '%'}}
        validate_claim_support('损耗下降7.2%', ['e'], evidence, 'claim')
        validate_claim_support('产量增速约-15%', ['f'], evidence, 'claim')

    def test_signed_values_must_match_the_printed_sign(self):
        evidence = {'e': {'quote': '变动为-4.7%', 'value_literal': '-4.7%', 'unit': '%'}}
        validate_claim_support('变动为-4.7%', ['e'], evidence, 'claim')
        positive = {'e': {'quote': '变动为4.7%', 'value_literal': '4.7%', 'unit': '%'}}
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support('变动为-4.7%', ['e'], positive, 'claim')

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
        with self.assertRaisesRegex(ValueError, 'percentages'):
            calculate(formula, {'a', 'b'}, evidence)

    def test_a_share_of_a_total_is_rounded_by_the_program_and_supports_the_sentence(self):
        road, total = 'E' + '1' * 24, 'E' + '2' * 24
        evidence = {road: {'quote': '道路用电 10,281 GWh', 'value_literal': '10,281', 'unit': 'GWh'},
                    total: {'quote': '交通用电合计 15,627 GWh', 'value_literal': '15,627', 'unit': 'GWh'}}
        formula = {'operator': '/', 'operands': [{'evidence_id': road}, {'evidence_id': total}], 'decimals': 1}
        self.assertEqual(calculate(formula, {road, total}, evidence), '65.8%')
        self.assertEqual(calculate(dict(formula, decimals=0), {road, total}, evidence), '66%')
        self.assertEqual(calculate(dict(formula, decimals=2), {road, total}, evidence), '65.79%')
        units = []
        claim = {'text': '据此计算，道路用电占交通用电的{calc:0}', 'evidence_ids': [road, total],
                 'calculations': [formula]}
        for row in evidence.values():
            row.update(source='sources/table.txt', location='table')
        compile_block({'kind': 'paragraph', 'claims': [claim]}, evidence, True, units, [])
        self.assertIn('65.8%', units[0]['statement'])
        validate_claim_support(units[0]['statement'], [road, total], evidence, 'claim', calculations=[formula])
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support(units[0]['statement'], [road, total], evidence, 'claim')
        for bad in (dict(formula, decimals=3), {key: formula[key] for key in ('operator', 'operands')},
                    dict(formula, operator='*')):
            with self.assertRaises(ValueError):
                calculate(bad, {road, total}, evidence)
        evidence[total].update(value_literal='0', quote='合计 0 GWh')
        with self.assertRaisesRegex(ValueError, 'zero'):
            calculate(formula, {road, total}, evidence)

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
