import unittest

from research_core import document
import test_synthesis_repair as fixtures
import test_synthesize as synthesis


class FormatContractTests(unittest.TestCase):
    def test_literal_special_characters_and_internal_id_are_normalized(self):
        eid = fixtures.IDS[0]
        text = '原文 <tag> [说明] *重点* ' + eid
        draft = {'title': '测试', 'blocks': [fixtures.paragraph({'text': text, 'evidence_ids': [eid]})]}
        body, markdown, _ = document.compile_body(draft, fixtures.EVIDENCE, synthesis.TASK)
        self.assertNotIn(eid, body['units'][0]['statement'])
        self.assertIn('&lt;tag&gt;', markdown)
        self.assertIn('&lbrack;说明&rbrack;', markdown)
        self.assertEqual(markdown.count('[' + eid + ']'), 1)
        document.parse_document(markdown, zh=True)

    def test_similar_headings_are_kept(self):
        eid = fixtures.IDS[0]
        draft = {'title': '测试', 'blocks': [
            {'kind': 'heading', 'level': 2, 'text': '经济增长的趋势'},
            fixtures.paragraph(fixtures.claim(0)),
            {'kind': 'heading', 'level': 2, 'text': '经济增长的趋势'},
            fixtures.paragraph(fixtures.claim(0)),
        ]}
        _, markdown, _ = document.compile_body(draft, fixtures.EVIDENCE, synthesis.TASK)
        parsed = document.parse_document(markdown, zh=True)
        self.assertEqual(len(parsed['tree']), 3)


if __name__ == '__main__':
    unittest.main()
