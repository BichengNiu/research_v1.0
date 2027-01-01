"""Draft-stage integrity: no record lost without a note, no number misread."""
import unittest

from research_core import document, validate
from research_core.document.attribution import scaled_amounts, validate_claim_support
from research_core.document.calculation import calculate
from research_app.stages.extraction import passes
from research_app.stages.synthesis import draft as drafting, review

A, B = 'E' + '1' * 24, 'E' + '2' * 24


def row(quote, literal, unit):
    return dict(quote=quote, value=literal, value_literal=literal, unit=unit, relation_anchors=[])


class UnprintedProvenance(unittest.TestCase):
    def test_unprinted_provenance_is_left_unspecified_and_the_record_survives(self):
        heading = dict(chunk_id="CHh", kind="heading", text="IMF：2026年10月《世界经济展望》", location="word/document.xml/body/73")
        text = "预计2027年通胀率降至2.5%。"
        body = dict(chunk_id="CHb", kind="paragraph", text=text, location="word/document.xml/body/74")
        source = dict(source="sources/report.docx", source_hash="sha256:" + "0" * 64, chunks=[heading, body])
        visible = {"CHh": heading, "CHb": body}
        raw = dict(chunk_id="CHb", quote=text, quote_start=0, summary="IMF预计2027年通胀率降至2.5%", subjects=["通胀率"],
                   information_type="预测/估计数据", information_subtype="预测数据", classification_reason="机构预测",
                   reference_period="2027年", value="2.5", unit="%", value_literal="2.5%", value_start=text.index("2.5%"))
        for field in ("original_institution", "attribution", "publication_date", "event_time"):
            with self.subTest(field=field):
                atom, = passes.attach_candidates([dict(raw, **{field: "国际货币基金组织"})], source, visible, "Report").values()
                self.assertNotEqual(atom.get(field), "国际货币基金组织")
                self.assertEqual(validate.atom_issues(source, atom, body, visible), [])


class DuplicateNotice(unittest.TestCase):
    def test_a_finding_that_points_at_a_note_is_described(self):
        claim = dict(text="增长6.5%", evidence_ids=[])
        sections = [dict(draft=dict(title="甲", blocks=[dict(kind="paragraph", note="增长6.5%为初值", claims=[claim])]))]
        issue = dict(section=0, block=0, claim=None, other=dict(section=0, block=0, claim=0), problem="重复")
        notice = review.duplicate_notice(sections, issue, {}, {(0, 0): (2, [3])}, {"language": "zh-CN"})
        self.assertIn("甲 第2节第3段附注：增长6.5%为初值", notice)
        self.assertIn("甲 第2节第3段第1句：增长6.5%", notice)

    def test_a_location_names_what_the_reader_sees(self):
        claims = [dict(text="甲" * 200 + "。", evidence_ids=[]) for _ in range(3)]
        table = dict(kind="table", headers=["指标", "数值"], rows=[dict(cells=["排放量", "5"], evidence_ids=[])] * 2)
        sections = [dict(draft=dict(title="排放", blocks=[dict(kind="paragraph", note="口径", claims=claims), table]))]
        # The long first block is published as paragraphs 4 (two sentences) and 5; the table is paragraph 6.
        positions = {(0, 0): (1, [4, 5]), (0, 1): (1, [6])}
        def describe(block, claim, positions):
            issue = dict(section=0, block=block, claim=claim, other=dict(section=0, block=1, claim=1), problem="重复")
            return review.duplicate_notice(sections, issue, {}, positions, {"language": "zh-CN"})
        self.assertIn("排放 第1节第4段第2句：", describe(0, 1, positions))
        self.assertIn("排放 第1节第5段第1句：", describe(0, 2, positions))
        self.assertIn("排放 第1节第5段附注：", describe(0, None, positions))
        self.assertIn("排放 第1节第6段第2行：指标：排放量；数值：5", describe(0, 0, positions))
        # Without a current page position no internal partition or block number is offered as one.
        gone = describe(0, 0, None)
        self.assertIn("排放 审查时位置（无当前页面段号）：", gone)
        self.assertNotIn("节块", gone)


class Magnitudes(unittest.TestCase):
    def test_a_denominator_or_a_metric_prefix_is_not_a_multiplier(self):
        self.assertEqual(scaled_amounts('12', '美元/百万英热单位'), [12])
        self.assertEqual(scaled_amounts('0.5', '元/千瓦时'), [0.5])
        for text in ('500千瓦', '500千瓦时', '500千克', '500千米'):
            self.assertEqual(scaled_amounts(text), [500], text)
        self.assertEqual(scaled_amounts('5', '万元/吨'), [50000])
        self.assertEqual(scaled_amounts('5', '万千瓦'), [50000])
        validate_claim_support('价格为12美元/百万英热单位', ['a'], {'a': row('price 12', '12', '美元/百万英热单位')}, 'claim')
        validate_claim_support('装机500千瓦', ['a'], {'a': row('capacity 500 kW', '500', 'kW')}, 'claim')

    def test_compound_magnitudes_are_read_whole(self):
        for text, value in (('3千万', 3e7), ('3百亿', 3e10), ('3千亿', 3e11), ('3十万', 3e5), ('3百万', 3e6),
                            ('3十亿', 3e9), ('3万亿', 3e12), ('3千', 3e3)):
            self.assertEqual(scaled_amounts(text), [value], text)
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support('人口为3千万人', ['a'], {'a': row('人口3000人', '3000', '人')}, 'claim')
        validate_claim_support('人口为3千万人', ['a'], {'a': row('population 30 million', '30 million', '人')}, 'claim')


class CitedFilenames(unittest.TestCase):
    def test_filename_digits_do_not_become_supported_facts(self):
        item = dict(row('供给量12', '12', 'GWh'), source='sources/a.xlsx', report_label='05-report.xlsx')
        evidence = {'a': item}
        validate_claim_support('《05-report.xlsx》显示供给量为12 GWh', ['a'], evidence, 'claim')
        for text in ('《05-report.xlsx》显示供给量为5 GWh',
                     '《05-report.xlsx》显示供给量为12 GWh，另有5 GWh',
                     '《05-report.xlsx》显示供给量为12 GWh，另有05 GWh',
                     '《05-other.xlsx》显示供给量为12 GWh'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'unsupported numbers.*5'):
                validate_claim_support(text, ['a'], evidence, 'claim')

    def test_filename_must_uniquely_identify_a_cited_source(self):
        first = dict(row('供给量12', '12', 'GWh'), source='sources/a.xlsx', report_label='05-report.xlsx')
        second = dict(row('供给量12', '12', 'GWh'), source='sources/b.xlsx', report_label='05-report.xlsx')
        for evidence, refs in (({'a': first, 'b': second}, ['a']),
                               ({'a': first, 'b': dict(second, report_label='06-report.xlsx')}, ['b']),
                               ({'a': dict(first, source=None)}, ['a'])):
            with self.subTest(evidence=evidence), self.assertRaisesRegex(ValueError, 'unsupported numbers.*5'):
                validate_claim_support('《05-report.xlsx》显示供给量为12 GWh', refs, evidence, 'claim')


class CitedNoteLocators(unittest.TestCase):
    def setUp(self):
        self.source = 'sources/report.pdf'
        self.note = dict(row('本年报的部分合计误差未作调整', '', ''), source=self.source,
                         report_label='04-report.pdf', location='page 2/block 24')
        self.table = dict(row('投资额为12亿元', '12', '亿元'), source=self.source,
                          report_label='04-report.pdf', location='page 8/table 1/row 1',
                          relation_anchors=[dict(quote='表6-1  投资情况')])
        self.evidence = {'note': self.note, 'table': self.table}

    def check(self, text, refs=('note',)):
        validate_claim_support(text, refs, self.evidence, 'note', source_locators=True)

    def test_cited_filename_and_verified_table_and_page_are_locators(self):
        self.check('资料来源：04-report.pdf，表6-1、第8页。部分合计误差未作调整。')
        self.check('资料来源：《04-report.pdf》，表 6-1，page 8。部分合计误差未作调整。')
        self.check('资料来源：04-report.pdf，表6-1，p. 8。部分合计误差未作调整。')
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support('资料来源：04-report.pdf，表6-1。', ['note'], self.evidence, 'claim')

    def test_recorded_table_note_with_anchored_original_explanation(self):
        source = 'sources/recorded.pdf'
        filename = '04-emission-survey-annual-report.pdf'
        explanation = dict(row('③本年报中，部分数据合计数或占比数由于小数位取舍不同而产生的计算误差，均未作机械调整，下同。', '', ''),
                           source=source, report_label=filename, location='page 2/block 24')
        table = dict(row('投资额/亿元,8406.5,5314.8,505.4,2586.4', '5314.8', '亿元'),
                     source=source, report_label=filename, location='page 8/table 1/row 1',
                     relation_anchors=[dict(quote='表6-1  2025 年全国环境污染治理投资情况')])
        text = ('资料来源：04-emission-survey-annual-report.pdf，表6-1及相应正文。'
                '原年报说明，部分合计数或占比数因小数位取舍产生的计算误差未作机械调整，下列各表同。')
        validate_claim_support(text, ['note'], {'note': explanation, 'table': table}, 'note', source_locators=True)

    def test_locator_numbers_neither_hide_nor_support_a_fact(self):
        for value in ('4', '6', '1', '8', '99.9', '6.5'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'unsupported numbers'):
                self.check(f'资料来源：04-report.pdf，表6-1，第8页。另有{value}亿元。')
        with self.assertRaisesRegex(ValueError, 'unsupported numbers.*6'):
            self.check('资料来源：04-report.pdf，表6-1。占比为6%。')
        # The table label is also present in an anchor of the cited evidence: its digits still are not data.
        with self.assertRaisesRegex(ValueError, 'unsupported numbers.*6'):
            self.check('资料来源：04-report.pdf，表6-1。另有6亿元。', ('table',))
        self.check('资料来源：04-report.pdf，表6-1。投资额为12亿元。', ('table',))
        self.table['value_literal'] = '表6-1'
        with self.assertRaisesRegex(ValueError, 'unsupported numbers.*6'):
            self.check('资料来源：04-report.pdf，表6-1。另有6亿元。', ('table',))

    def test_unverified_or_ambiguous_locators_are_not_discarded(self):
        for text in ('资料来源：05-report.pdf。', '资料来源：04-report.pdf，表9-9。',
                     '资料来源：04-report.pdf，第99页。'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'unsupported numbers'):
                self.check(text)
        self.evidence['other'] = dict(self.table, source='sources/other.pdf')
        with self.assertRaisesRegex(ValueError, 'unsupported numbers.*4'):
            self.check('资料来源：04-report.pdf。部分合计误差未作调整。')

    def test_other_source_table_and_page_are_not_treated_as_cited_locators(self):
        self.evidence['other'] = dict(self.table, source='sources/other.pdf', report_label='other.pdf',
                                      location='page 99/table 1',
                                      relation_anchors=[dict(quote='表9-9 别的资料')])
        for text in ('表9-9的说明', '第99页的说明'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'unsupported numbers'):
                self.check(text)

    def test_english_locator_is_not_a_suffix_of_an_ordinary_word(self):
        self.table['relation_anchors'] = [dict(quote='Table 6 Investment')]
        self.check('See Table 6 for the explanation.')
        with self.assertRaisesRegex(ValueError, 'unsupported numbers.*6'):
            self.check('vegetable 6 tonnes')


class CalculationMagnitudes(unittest.TestCase):
    def evidence(self, first, second, unit):
        return {A: row(first, first, unit), B: row(second, second, unit)}

    def formula(self, operator):
        result = dict(operator=operator, operands=[dict(evidence_id=A), dict(evidence_id=B)])
        return dict(result, decimals=1) if operator == '/' else result

    def test_operands_are_compared_at_their_printed_magnitudes(self):
        evidence = self.evidence('8000亿', '1.2万亿', '美元')
        self.assertEqual(calculate(self.formula('-'), [A, B], evidence), '-4000')
        self.assertEqual(calculate(self.formula('/'), [A, B], evidence), '66.7%')
        calculations = [self.formula('-')]
        validate_claim_support('差额为-4000亿美元', [A, B], evidence, 'claim', calculations=calculations)
        validate_claim_support('差额为-0.4万亿美元', [A, B], evidence, 'claim', calculations=calculations)
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support('差额为-4000美元', [A, B], evidence, 'claim', calculations=calculations)

    def test_a_unit_magnitude_stays_the_scale_of_the_result(self):
        evidence = self.evidence('43733', '10325', '万吨')
        calculations = [self.formula('-')]
        self.assertEqual(calculate(self.formula('-'), [A, B], evidence), '33408')
        validate_claim_support('净进口33408万吨', [A, B], evidence, 'claim', calculations=calculations)
        validate_claim_support('净进口\t33408', [A, B], evidence, 'claim', calculations=calculations)
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            validate_claim_support('净进口33408吨', [A, B], evidence, 'claim', calculations=calculations)


class AbstractCalculations(unittest.TestCase):
    def test_an_abstract_may_restate_a_value_the_body_calculated(self):
        evidence = {A: row('进口50万吨', '50', '万吨'), B: row('出口20万吨', '20', '万吨')}
        formula = dict(operator='-', operands=[dict(evidence_id=A), dict(evidence_id=B)])
        units = [dict(id='S001', statement='净进口30万吨', evidence_ids=[A, B], calculations=[formula])]
        document.validate_abstract(f'净进口30万吨[{A}][{B}]。', {A, B}, evidence, units)
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            document.validate_abstract(f'净进口30万吨[{A}]。', {A, B}, evidence, units)
        with self.assertRaisesRegex(ValueError, 'unsupported numbers'):
            document.validate_abstract(f'净进口30万吨[{A}][{B}]。', {A, B}, evidence)


class WithheldContent(unittest.TestCase):
    def test_nothing_is_dropped_without_a_record(self):
        evidence = {A: row('增长5%', '5%', '%')}
        good = dict(text='增长5%', evidence_ids=[A])
        draft = dict(limitations=[], blocks=[
            dict(kind='paragraph', claims=['写成字符串的一句话', good]),
            dict(kind='quote', text='无法识别的块'),
            dict(kind='paragraph', note='整段的附注', claims=[dict(text='增长999%', evidence_ids=[A])])])
        revised, notices = drafting.withhold_invalid(draft, evidence, dict(language='zh'), '甲')
        self.assertEqual(revised['blocks'], [dict(kind='paragraph', claims=[good])])
        recorded = '\n'.join(revised['limitations'])
        for lost in ('写成字符串的一句话', '无法识别的块', '增长999%', '整段的附注'):
            self.assertIn(lost, recorded)
        self.assertEqual(len(notices), 4)


class ReferenceLinks(unittest.TestCase):
    def test_a_link_reaches_the_page_as_recorded(self):
        import tempfile
        from pathlib import Path
        from test_synthesize import TASK, candidate, project, retrieval
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'project'
            project(root)
            retrieval(root, 'R')
            snapshot, evidence = document.upstream(root, 'R')
            compiled, markdown = candidate(evidence)
            compiled['references'][0]['url'] = 'https://example.com/?a=1&region=ae&copy=2'
            parsed = document.parse_document(markdown, zh=True)
            document.validate_candidate(compiled, parsed, evidence, TASK)
            page = document.render_publication(compiled, parsed, evidence, TASK, snapshot)[1]
        self.assertIn('href="https://example.com/?a=1&amp;region=ae&amp;copy=2"', page)


if __name__ == '__main__':
    unittest.main()
