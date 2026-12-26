"""The table or paragraph of each atom is recorded from the parse structure at intake."""
from io import BytesIO
from unittest import TestCase
from zipfile import ZipFile

from research_core import information, ingest, retrieve, validate
from research_app.stages.source_blocks import source_blocks


def blocks_of(doc):
    found = validate.chunk_blocks(doc)
    return [found[chunk["chunk_id"]] for chunk in doc["chunks"]]


def docx_bytes():
    def paragraph(text):
        return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"

    def table(*rows):
        return "<w:tbl>" + "".join("<w:tr>" + "".join(f"<w:tc>{paragraph(cell)}</w:tc>" for cell in row) + "</w:tr>"
                                   for row in rows) + "</w:tbl>"

    body = (paragraph("Lead text.") + table(["a", "1"], ["b", "2"]) + paragraph("Between.")
            + table(["c", "3"]) + table(["d", "4"]))
    raw = BytesIO()
    with ZipFile(raw, "w") as archive:
        archive.writestr("word/document.xml",
                         '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                         f"<w:body>{body}</w:body></w:document>")
    return raw.getvalue()


def pdf_bytes():
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page()
    for top, rows in ((50, [["item", "value"], ["oil", "1"]]), (130, [["name", "n"], ["gas", "2"]])):
        for i in range(len(rows) + 1):
            page.draw_line((50, top + 20 * i), (250, top + 20 * i))
        for x in (50, 150, 250):
            page.draw_line((x, top), (x, top + 20 * len(rows)))
        for i, row in enumerate(rows):
            for j, cell in enumerate(row):
                page.insert_text((55 + 100 * j, top + 15 + 20 * i), cell)
    return doc.tobytes()


def xlsx_bytes():
    from openpyxl import Workbook
    book = Workbook()
    first = book.active
    first.title = "进口"
    for row in (["品类", "金额"], ["药品", 1], [None, None], ["汽车", 2]):
        first.append(row)
    book.create_sheet("出口").append(["原油", 3])
    raw = BytesIO()
    book.save(raw)
    return raw.getvalue()


class ParseStructureBlocks(TestCase):
    def test_markdown_pipe_runs_are_one_table_and_blank_lines_separate_tables(self):
        doc = ingest.parse_document(
            b"# T\n\nIntro | not a table.\n| a | b |\n|---|---|\n| c | 1 |\n| d | 2 |\n\n| e | 3 |\nTail.\n",
            "sources/a.md")
        self.assertEqual(blocks_of(doc), ["line 1/heading 1", "line 3", "line 4", "line 4", "line 4", "line 4",
                                          "line 9", "line 10"])

    def test_word_tables_and_paragraphs(self):
        doc = ingest.parse_document(docx_bytes(), "sources/a.docx")
        self.assertEqual(blocks_of(doc), ["word/document.xml/body/1", "word/document.xml/body/2",
                                          "word/document.xml/body/2", "word/document.xml/body/3",
                                          "word/document.xml/body/4", "word/document.xml/body/5"])

    def test_blank_rows_and_sheets_separate_spreadsheet_and_delimited_tables(self):
        doc = ingest.parse_document(xlsx_bytes(), "sources/a.xlsx")
        self.assertEqual(blocks_of(doc), ["进口!A1:B1", "进口!A1:B1", "进口!A4:B4", "出口!A1:B1"])
        doc = ingest.parse_document(b'name,value\nx,"1\n2"\ny,2\n\nother,3\n', "sources/a.csv")
        self.assertEqual(blocks_of(doc), ["line 1", "line 1", "line 1", "line 6"])
        # Excel saves an empty row of a CSV as delimiters only, with no gap in the line numbers.
        for name, raw in (("a.csv", b"a,b,c\nx,1,2\n,,\nother,3,4\ny,5,6\n"),
                          ("b.csv", b"a;b;c\nx;1;2\n ; ; \nother;3;4\ny;5;6\n")):
            with self.subTest(name=name):
                doc = ingest.parse_document(raw, "sources/" + name)
                self.assertEqual(blocks_of(doc), ["line 1", "line 1", "line 3", "line 4", "line 4"])

    def test_html_and_web_rows_form_one_table_per_uninterrupted_run(self):
        doc = ingest.parse_document(
            b"<body><p>Lead</p><table><tr><td>a</td></tr><tr><td>b</td></tr></table><p>Mid</p>"
            b"<table><tr><td>c</td></tr></table></body>", "sources/a.html")
        self.assertEqual(blocks_of(doc), ["HTML block 1 (p)", "HTML block 2 (tr)", "HTML block 2 (tr)",
                                          "HTML block 4 (p)", "HTML block 5 (tr)"])
        web = dict(backend="web", chunks=[
            dict(chunk_id=str(n), location=f"web/{n:05d}/{kind}", kind=kind, text="x")
            for n, kind in enumerate(["table_caption", "table_row", "table_row", "paragraph", "table_row"], 1)])
        self.assertEqual(blocks_of(web), ["web/00001/table_caption", "web/00002/table_row",
                                          "web/00002/table_row", "web/00004/paragraph", "web/00005/table_row"])

    def test_adjacent_pdf_tables_stay_apart(self):
        doc = ingest.parse_document(pdf_bytes(), "sources/a.pdf")
        self.assertEqual(blocks_of(doc), ["page 1/table 1"] * 2 + ["page 1/table 2"] * 2)

    def test_pdf_table_rows_share_the_page_table_and_long_units_stay_one_block(self):
        pdf = dict(backend="pdf-local", chunks=[
            dict(chunk_id=str(n), location=location, kind=kind, text="x") for n, (location, kind) in enumerate([
                ("page 1/table 1/row 1", "csv_row"), ("page 1/table 1/row 2", "csv_row"),
                ("page 1/block 3/chars 1-4000", "text_block"), ("page 1/block 3/chars 4001-5000", "text_block")])])
        self.assertEqual(blocks_of(pdf), ["page 1/table 1"] * 2 + ["page 1/block 3"] * 2)


class RecordedAtIntake(TestCase):
    def setUp(self):
        self.doc = ingest.parse_document(b"| a | b |\n|---|---|\n| c | 1 |\n| d | 2 |\n", "sources/a.md")

    def atom(self, chunk, **extra):
        return dict(id="E" + "0" * 24, chunk_id=chunk["chunk_id"], quote=chunk["text"], quote_start=0, **extra)

    def test_intake_records_the_program_value_over_the_submitted_one(self):
        chunk = self.doc["chunks"][3]
        bundle = retrieve.host_bundle(dict(evidence=[self.atom(chunk, source_block="submitted")], reviews=[]),
                                      self.doc)
        self.assertEqual(bundle["evidence"][0]["source_block"], "line 1")

    def test_validation_rejects_a_block_that_the_parse_does_not_support(self):
        chunk = self.doc["chunks"][3]
        self.assertIn("source block mismatch", validate.block_issues(
            self.atom(chunk, source_block="line 4"), validate.chunk_blocks(self.doc)))
        self.assertEqual(validate.block_issues(
            self.atom(chunk, source_block="line 1"), validate.chunk_blocks(self.doc)), [])
        self.assertEqual(validate.block_issues(self.atom(chunk), validate.chunk_blocks(self.doc)), [])

    def test_the_block_is_an_allowed_field_and_not_part_of_the_claim_identity(self):
        atom = dict(source="sources/a.md", summary="claim")
        self.assertEqual(information.initial_claim_id(atom),
                         information.initial_claim_id(dict(atom, source_block="line 1")))
        self.assertNotIn("unsupported", str(validate.retained_field_issues(dict(atom, source_block="line 1"))))


class GroupingUsesTheRecord(TestCase):
    @staticmethod
    def row(line, block=None):
        row = dict(source="a", source_hash="h", location=f"line {line}", quote="| x |", quote_start=0)
        return dict(row, source_block=block) if block else row

    def test_a_table_with_a_missing_row_stays_one_group(self):
        rows = [self.row(n, "line 172") for n in (172, 173, 174, 176)] + [self.row(186, "line 186")]
        self.assertEqual(source_blocks(rows, lambda _: True), [[0, 1, 2, 3], [4]])

    def test_the_same_block_name_in_another_document_is_another_group(self):
        rows = [dict(self.row(1, "line 1"), source=source) for source in ("a", "b")]
        self.assertEqual(source_blocks(rows, lambda _: True), [[0], [1]])

    def test_an_oversized_recorded_table_is_split_by_row(self):
        rows = [self.row(n, "line 172") for n in (172, 173)]
        self.assertEqual(source_blocks(rows, lambda block: len(block) == 1), [[0], [1]])

    def test_evidence_without_a_record_is_grouped_as_before(self):
        rows = [self.row(n) for n in (172, 173, 174, 176)]
        self.assertEqual(source_blocks(rows, lambda _: True), [[0, 1, 2], [3]])
