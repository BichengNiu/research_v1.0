"""Table context survives real parser output and extraction batch splits."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from research_app.stages.extraction import batches
from research_core import common, ingest, validate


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


def two_sheets():
    """Two sheets with their own title and header; the first ends with a detached footnote."""
    from openpyxl import Workbook
    workbook = Workbook()
    oil, gas = workbook.active, workbook.create_sheet('Gas')
    oil.title = 'Oil'
    for row in ROWS + [[None], [None], ['Note: excludes condensate']]:
        oil.append(row)
    for row in [['Gas supply', ''], ['Unit: bcm', ''], ['Region', 'Volume']] + [
            [f'Field {i}', str(200 + i)] for i in range(30)]:
        gas.append(row)
    out = BytesIO()
    workbook.save(out)
    doc = ingest.parse_document(out.getvalue(), 'sources/two.xlsx')
    assert doc['parse_status'] == 'parsed', doc['issues']
    return doc


def sheets(rows):
    return {row['location'].split('!')[0] for row in rows}


class WorksheetContext(unittest.TestCase):
    def setUp(self):
        self.doc = two_sheets()
        self.chunks = self.doc['chunks']
        self.oil_last = next(row for row in self.chunks if 'Product 29' in row['text'])
        self.gas_first = next(row for row in self.chunks if 'Gas supply' in row['text'])

    def test_batch_context_never_leaves_the_target_worksheets(self):
        for limit in (1, 250, None):
            for _, _, group, adjacent in batches.batch_context(self.chunks, output_limit=limit):
                with self.subTest(limit=limit, first=group[0]['location']):
                    self.assertLessEqual(sheets(adjacent), sheets(group))

    def test_last_rows_keep_their_headings_and_footnote(self):
        group, adjacent = next((group, adjacent) for _, _, group, adjacent
                               in batches.batch_context(self.chunks, output_limit=1)
                               if self.oil_last in group)
        visible = ' '.join(row['text'] for row in group + adjacent)
        for text in ('Title', 'Unit: tonnes', 'Item', 'Note: excludes condensate'):
            self.assertIn(text, visible)
        self.assertEqual(sheets(adjacent), {'Oil'})

    def test_retry_context_stays_in_the_pending_rows_worksheet(self):
        required = batches.required_context(self.chunks)
        for row in (self.oil_last, self.chunks[self.chunks.index(self.gas_first) - 1], self.gas_first):
            with self.subTest(location=row['location']):
                nearby = batches.pending_context(self.chunks, required, {row['chunk_id']})
                self.assertEqual(sheets(nearby), sheets([row]))

    def test_revision_context_stays_in_the_revised_rows_worksheet(self):
        previous = dict(review_method='same_context', reviews=[],
                        evidence=[dict(id='e1', chunk_id=self.gas_first['chunk_id'])])
        with TemporaryDirectory() as temp:
            work = batches.prepare_atom_work(
                self.doc, dict(parse_checksum=common.key(self.doc)), [dict(evidence='e1')], Path(temp),
                lambda instructions, payload: None, 'Report', previous)
        task, = work['tasks']
        self.assertEqual(task['group'], [self.gas_first])
        self.assertIn('Unit: bcm', ' '.join(row['text'] for row in task['adjacent']))
        self.assertEqual(sheets(task['adjacent']), {'Gas'})

    def test_blank_row_join_does_not_cross_worksheets(self):
        rows = [dict(chunk_id=f'{sheet}{n}', kind='csv_row', location=f'{sheet}!A{n}:B{n}', text=f'{sheet},{n}')
                for sheet, n in (('a', 1), ('a', 2), ('b', 4), ('b', 5))]
        self.assertEqual([[row['chunk_id'] for row in group] for group in validate.table_groups(rows)],
                         [['a1', 'a2'], ['b4', 'b5']])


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
