import unittest

from research_core import validate


class ModelFields(unittest.TestCase):
    def test_table_forecast_marker_does_not_override_model_classification(self):
        text = '| 指标 | 2026f |\n| --- | --- |\n| 增长预测 | 7.2% |'
        chunk = dict(chunk_id='C', kind='visual_transcription', location='image 1', text=text)
        row = '| 增长预测 | 7.2% |'
        atom = dict(chunk_id='C', quote=row, quote_start=text.index(row), value='7.2',
                    value_literal='7.2%', value_start=text.index('7.2%'), unit='%',
                    information_type='事实数据', information_subtype='水平数据',
                    classification_reason='原表记录数值', original_institution='机构甲')
        result = validate.host_context(atom, chunk, [chunk])
        for key in ('information_type', 'information_subtype', 'classification_reason', 'original_institution'):
            self.assertEqual(result[key], atom[key])

    def test_caption_does_not_overwrite_model_institution(self):
        text = '进口100吨。\n数据来源：机构乙。'
        chunk = dict(chunk_id='C', kind='visual_transcription', location='image 1', text=text)
        atom = dict(chunk_id='C', quote='进口100吨。', quote_start=0, value='100',
                    value_literal='100吨', value_start=2, unit='吨', original_institution='机构甲')
        self.assertEqual(validate.host_context(atom, chunk, [chunk])['original_institution'], '机构甲')

    def test_cautious_wording_does_not_change_classification(self):
        text = '该预测较此前判断更为谨慎。'
        chunk = dict(chunk_id='C', kind='paragraph', text=text)
        atom = dict(quote=text, value=None, information_type='预测/估计数据',
                    information_subtype='预测数据', classification_reason='模型原有理由')
        result = validate.host_context(atom, chunk, [chunk])
        self.assertEqual([result[k] for k in ('information_type', 'information_subtype', 'classification_reason')],
                         [atom[k] for k in ('information_type', 'information_subtype', 'classification_reason')])


if __name__ == '__main__':
    unittest.main()
