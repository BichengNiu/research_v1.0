"""Table context survives real parser output and extraction batch splits."""
from io import BytesIO
import unittest
from zipfile import ZipFile

from research_app.stages.extraction import batches
from research_core import ingest


ROWS = [['Title', ''], ['Unit: tonnes', ''], ['Item', 'Amount']]
ROWS += [[f'Product {i}', str(100 + i)] for i in range(30)]


def docx():
    table = ''.join('<w:tr>' + ''.join(f'<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>'
                                       for cell in row) + '</w:tr>' for row in ROWS)
    out = BytesIO()
    with ZipFile(out, 'w') as archive:
        archive.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                         '<w:body><w:tbl>' + table + '</w:tbl></w:body></w:document>')
    return out.getvalue()


def xlsx():
    from openpyxl import Workbook
    workbook = Workbook()
    for row in ROWS:
        workbook.active.append(row)
    out = BytesIO()
    workbook.save(out)
    return out.getvalue()


def pdf():
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page(width=400, height=900)
    for i in range(len(ROWS) + 1):
        page.draw_line((30, 30 + i * 24), (360, 30 + i * 24))
    for x in (30, 230, 360):
        page.draw_line((x, 30), (x, 30 + len(ROWS) * 24))
    for i, row in enumerate(ROWS):
        for j, cell in enumerate(row):
            if cell:
                page.insert_text(((35, 235)[j], 46 + i * 24), cell)
    return doc.tobytes()


class ParsedTableBatches(unittest.TestCase):
    def test_headings_are_visible_in_each_format(self):
        csv = '\n'.join(','.join(row) for row in ROWS).encode()
        markdown = '\n'.join('| ' + ' | '.join(row) + ' |' for row in ROWS).encode()
        html = ('<table>' + ''.join('<tr>' + ''.join('<td>' + cell + '</td>' for cell in row) + '</tr>'
                                   for row in ROWS) + '</table>').encode()
        for name, raw in (('x.docx', docx()), ('x.xlsx', xlsx()), ('x.csv', csv),
                          ('x.pdf', pdf()), ('x.md', markdown), ('x.html', html)):
            with self.subTest(name=name):
                doc = ingest.parse_document(raw, 'sources/' + name)
                self.assertEqual(doc['parse_status'], 'parsed', doc['issues'])
                groups = list(batches.batch_context(doc['chunks'], output_limit=250))
                self.assertGreater(len(groups), 1)
                target, adjacent = groups[-1][2:]
                visible = ' '.join(row['text'] for row in target + adjacent)
                for text in ('Title', 'Unit: tonnes', 'Item', 'Amount'):
                    self.assertIn(text, visible)


if __name__ == '__main__':
    unittest.main()
