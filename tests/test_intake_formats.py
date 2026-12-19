"""Offline upload, bibliography and persisted parsing for each intake format."""
import csv
from io import BytesIO, StringIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import pymupdf
from openpyxl import Workbook

from research_app import intake, jobs, library_ingest, projects
from research_core import ingest


def package(parts):
    raw = BytesIO()
    with ZipFile(raw, "w") as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return raw.getvalue()


def word_fixture():
    def paragraph(text):
        return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"

    def part(tag, text):
        return f'<w:{tag} xmlns:w="{ingest.W[1:-1]}">{text}</w:{tag}>'

    rows = "".join("<w:tr>" + "".join(f"<w:tc>{paragraph(cell)}</w:tc>" for cell in row) + "</w:tr>"
                   for row in (("指标", "数值"), ("收入", "42")))
    body = paragraph("资料报告") + f"<w:tbl>{rows}</w:tbl>" + paragraph("正文末行")
    return package({
        "word/document.xml": part("document", f"<w:body>{body}</w:body>"),
        "word/header1.xml": part("hdr", paragraph("页眉机构")),
        "word/footnotes.xml": part("footnotes", '<w:footnote w:id="1">' + paragraph("脚注来源") + "</w:footnote>"),
    })


def workbook_fixture():
    workbook = Workbook()
    workbook.properties.title = "资料报告"
    sheet = workbook.active
    sheet.title = "统计"
    sheet.append(["合并标题", None, "补充"])
    sheet.merge_cells("A1:B1")
    sheet.append(["收入", "=40+2", 0])
    sheet.append(["末行", None, "备注"])
    workbook.create_sheet("第二表").append(["第二表内容", 10])
    workbook.create_sheet("空表")
    merged = workbook.create_sheet("尾部合并")
    merged.append(["单独的合并标题"])
    merged.merge_cells("A1:C1")
    hidden = workbook.create_sheet("隐藏表")
    hidden.sheet_state = "hidden"
    hidden.append(["隐藏表内容", 20])
    raw = BytesIO()
    workbook.save(raw)
    with ZipFile(raw) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    path = "xl/worksheets/sheet1.xml"
    # Simulate a producer that writes correct cells but stale dimension metadata.
    parts[path] = parts[path].replace(b'<dimension ref="A1:C3"', b'<dimension ref="A1:A1"')
    parts[path], replaced = re.subn(rb"<f>40\+2</f>(?:<v></v>|<v\s*/>)", b"<f>40+2</f><v>42</v>", parts[path])
    assert replaced == 1
    return package(parts)


def pdf_fixture():
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((50, 40), "资料报告", fontname="china-s")
        for x in (50, 150, 250):
            page.draw_line((x, 70), (x, 130))
        for y in (70, 90, 110, 130):
            page.draw_line((50, y), (250, y))
        for y, row in zip((84, 104, 124), (("Item", "Value"), ("Oil", "42"), ("Gas", "17"))):
            for x, cell in zip((55, 155), row):
                page.insert_text((x, y), cell)
        pdf.new_page().insert_text((50, 40), "第二页正文", fontname="china-s")
        pdf.new_page().insert_text((50, 40), "第三页末行", fontname="china-s")
        return pdf.tobytes()


class IntakeFormats(unittest.TestCase):
    @staticmethod
    def bibliography_fixture(prompt, payload):
        title = "资料报告"
        block = next(row for row in payload["blocks"] if title in row["text"])
        return {"source_type": "report", "fields": {
            "title": {"value": title, "quote": title, "chunk_id": block["chunk_id"]}
        }}

    def step_through_intake(self, filename, raw):
        with TemporaryDirectory() as scratch, patch.object(
                jobs, "job_generator", return_value=self.bibliography_fixture):
            folder, duplicates = library_ingest.initialize_batch(
                Path(scratch), [(filename, raw)], provider="chatgpt", api_key=None, credential_secret=None)
            self.assertEqual(duplicates, [])
            state = projects.read_project(folder)
            self.assertEqual(state["phase"], "bibliography_review")
            source = state["sources"][0]
            self.assertEqual(source["label"], filename)
            self.assertEqual((folder / source["source"]).read_bytes(), raw)
            book = state["books"][source["source"]]
            self.assertEqual(book["fields"]["title"]["value"], "资料报告")
            with projects.project_lock(folder):
                record = intake.parsed_upload(folder, source["source"], persist=True)
            self.assertEqual(intake.parsed_upload(folder, source["source"]), record)
            self.assertEqual(record["parse_status"], "parsed", record["issues"])
            return record["chunks"]

    def test_text_encodings_and_markdown_structure(self):
        for encoding in ("utf-8", "utf-8-sig", "gbk"):
            with self.subTest(encoding=encoding):
                rows = ["资料报告", "第一行正文", "最后一行正文"]
                chunks = self.step_through_intake("报告.txt", "\r\n".join(rows).encode(encoding))
                self.assertEqual([chunk["text"] for chunk in chunks], rows)
        for suffix in ("md", "markdown"):
            with self.subTest(suffix=suffix):
                rows = ["# 资料报告", "正文", "### 三级标题", "```", "# 代码", "```",
                        "另一节", "-------", "末行"]
                chunks = self.step_through_intake(f"报告.{suffix}", "\n".join(rows).encode("utf-8-sig"))
                self.assertEqual([chunk["text"] for chunk in chunks], rows)
                self.assertEqual([chunk["location"] for chunk in chunks if chunk["kind"] == "heading"],
                                 ["line 1/heading 1", "line 3/heading 3", "line 7/heading 2"])

    def test_csv_encodings_delimiters_and_multiline_rows(self):
        rows = [["资料报告"], ["指标", "数值", "备注"], ["收入", "1,234", "第一行\r\n第二行"],
                ["支出", "42", "含有;和\t字符"], ["合计", "1276", ""]]
        for encoding in ("utf-8", "utf-8-sig", "gbk"):
            for delimiter in (",", ";", "\t"):
                with self.subTest(encoding=encoding, delimiter=delimiter):
                    stream = StringIO(newline="")
                    csv.writer(stream, delimiter=delimiter).writerows(rows)
                    chunks = self.step_through_intake("报告.csv", stream.getvalue().encode(encoding))
                    self.assertEqual([next(csv.reader(StringIO(chunk["text"], newline=""))) for chunk in chunks], rows)
                    self.assertEqual([chunk["location"] for chunk in chunks],
                                     ["line 1", "line 2", "lines 3-4", "line 5", "line 6"])

    def test_excel_all_nonempty_sheets_merged_cells_and_cached_formulas(self):
        chunks = self.step_through_intake("报告.xlsx", workbook_fixture())
        self.assertEqual([(chunk["location"], chunk["text"]) for chunk in chunks], [
            ("统计!A1:C1", "合并标题,,补充"), ("统计!A2:C2", "收入,42,0"), ("统计!A3:C3", "末行,,备注"),
            ("第二表!A1:B1", "第二表内容,10"), ("尾部合并!A1:C1", "单独的合并标题,,"),
            ("隐藏表!A1:B1", "隐藏表内容,20"),
        ])

    def test_word_body_table_header_and_footnote(self):
        rows = self.step_through_intake("报告.docx", word_fixture())
        self.assertEqual([chunk["text"] for chunk in rows],
                         ["资料报告", "指标 | 数值", "收入 | 42", "正文末行", "脚注来源", "页眉机构"])
        self.assertEqual([chunk["kind"] for chunk in rows].count("table_row"), 2)

    def test_pdf_all_pages_and_table_rows(self):
        chunks = self.step_through_intake("报告.pdf", pdf_fixture())
        self.assertEqual({chunk["page"] for chunk in chunks}, {1, 2, 3})
        self.assertEqual([chunk["text"] for chunk in chunks if chunk["kind"] == "csv_row"],
                         ["Item,Value", "Oil,42", "Gas,17"])
        self.assertEqual([chunk["text"] for chunk in chunks if chunk["kind"] == "text_block"],
                         ["资料报告", "第二页正文", "第三页末行"])

    def test_html_metadata_mixed_body_and_table(self):
        html = """<html><head><title>资料报告</title></head><body><h1>资料报告</h1>
        <div>散排<strong>正文</strong><p>段落</p>段落后的文字</div><table><caption>指标表</caption>
        <tr><th>指标</th><th>数值</th></tr><tr><td>收入</td><td>42</td></tr>
        <tr><td>末行</td><td>17</td></tr></table><script>隐藏脚本</script></body></html>"""
        chunks = self.step_through_intake("报告.html", html.encode())
        self.assertEqual([chunk["text"] for chunk in chunks],
                         ["资料报告", "散排正文", "段落", "段落后的文字", "指标表", "指标,数值", "收入,42", "末行,17"])

    def test_html_wrapper_elements_keep_block_structure(self):
        cases = {
            "form.html": "<body><form><h1>资料报告</h1><p>12</p><p>34</p></form></body>",
            "center.html": "<body><center><h1>资料报告</h1><p>12</p><p>34</p></center></body>",
            "span.html": "<body><span><h1>资料报告</h1><p>12</p><p>34</p></span></body>",
            "doctype.html": "<!DOCTYPE html><html><h1>资料报告</h1><p>12</p><p>34</p></html>",
            "nobody.html": "<html><h1>资料报告</h1><p>12</p><p>34</p></html>",
        }
        for name, html in cases.items():
            with self.subTest(name=name):
                chunks = self.step_through_intake(name, html.encode())
                self.assertEqual([chunk["text"] for chunk in chunks], ["资料报告", "12", "34"])
        table = "<body><font><h1>资料报告</h1><table><tr><td>a</td><td>1</td></tr></table></font></body>"
        chunks = self.step_through_intake("font.html", table.encode())
        self.assertEqual([(chunk["kind"], chunk["text"]) for chunk in chunks], [("heading", "资料报告"), ("csv_row", "a,1")])

    def test_upload_size_empty_and_legacy_guidance(self):
        cases = [
            ([("报告.txt", b"")], "空文件"),
            ([("报告.doc", b"old")], "请另存为 .docx / .xlsx 后再上传"),
            ([("报告.XLS", b"old")], "请另存为 .docx / .xlsx 后再上传"),
            ([("报告.md", b"x" * (projects.MAX_SOURCE_BYTES + 1))], "单份 20 MiB"),
        ]
        for uploads, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                projects.upload_inventory(uploads, "sources")

    def test_corrupt_and_blank_files_fail_before_bibliography_call(self):
        cases = {
            "坏.pdf": b"%PDF-invalid", "坏.docx": package({"word/document.xml": "<invalid"}),
            "坏.xlsx": package({"xl/workbook.xml": "<invalid"}), "坏.txt": b"\xff",
            "坏.csv": b'head,value\n"unclosed', "空.md": b" \r\n ", "坏.html": b"\xff",
        }
        for filename, raw in cases.items():
            with self.subTest(filename=filename), TemporaryDirectory() as scratch, patch.object(
                    jobs, "job_generator") as generator:
                with self.assertRaisesRegex(ValueError, r"「.+」.*(?:重新上传|检查原件|另存)"):
                    library_ingest.initialize_batch(Path(scratch), [(filename, raw)], provider="chatgpt",
                                                    api_key=None, credential_secret=None)
                generator.return_value.assert_not_called()
                self.assertFalse(list(Path(scratch).glob(".intake/*/state.json")))
