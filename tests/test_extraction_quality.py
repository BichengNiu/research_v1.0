"""Extraction data quality: section context, table headers, provenance, duplicates and numeric bounds."""
import io
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from research_core import common, retrieve
from research_core import validate
from research_app.stages.extraction import batches as batches_mod, contracts, passes as passes_mod, protocol

from research_core import ingest

HEADER = "| 行业 | 实际增速 | GDP占比 |\n| --- | --- | --- |\n| GDP总量 | -2.3% | 100% |\n"
ROWS = "| 房地产业 | -2.5% | 11.8% |\n| 制造业 | -0.9% | — |\n"
IMAGE = "word/document.xml/image 1/word/media/image1.png"


def unparsed_layout_document(sentence="机构A预计2027年石油GDP增长6.5%。", *, drawing=False):
    """A DOCX with a merged cell and a picture part that no drawing places, so parsing stays partial."""
    picture = '<w:p><w:r><w:drawing><a:blip r:embed="img"/></w:drawing></w:r></w:p>' if drawing else ""
    raw = io.BytesIO()
    with ZipFile(raw, "w") as archive:
        archive.writestr("word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><w:body>'
            f'<w:p><w:r><w:t>{sentence}</w:t></w:r></w:p>{picture}'
            '<w:tbl><w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr>'
            '<w:p><w:r><w:t>机构B统计口径</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>')
        if drawing:
            archive.writestr("word/_rels/document.xml.rels",
                             '<Relationships><Relationship Id="img" Type="test/image" Target="media/image1.png"/></Relationships>')
            archive.writestr("word/media/image1.png", b"picture")
        archive.writestr("word/media/background.png", b"background")
    return raw.getvalue()


def confirmation_adapter(raw, issues):
    return dict(source_hash=ingest.digest(raw), images=[],
                confirmation=dict(confirmed_issues=list(issues), confirmed_at="2026-12-25T11:00:00+00:00"))


def visual_chunks():
    first = dict(chunk_id="CHhead", kind="visual_transcription", text=HEADER,
                 location=f"{IMAGE}/chars 1-{len(HEADER)}")
    second = dict(chunk_id="CHrows", kind="visual_transcription", text=ROWS,
                  location=f"{IMAGE}/chars {len(HEADER)+1}-{len(HEADER)+len(ROWS)}")
    return first, second


def raw_atom(chunk, quote, literal, **fields):
    start = chunk["text"].index(quote)
    return dict(dict(chunk_id=chunk["chunk_id"], quote=quote, quote_start=start, summary="房地产业占迪拜实际GDP 11.8%",
                     subjects=["房地产业"], information_type="事实数据", information_subtype="结构数据",
                     classification_reason="表格数值", reference_period="2026年上半年", value=literal.rstrip("%"),
                     unit="%", value_literal=literal, value_start=start + quote.index(literal)), **fields)


def review_record(chunk, evidence):
    ids = [atom["id"] for atom in evidence]
    decision = dict(decision="include" if ids else "exclude", candidates=ids, reason="原表")
    return dict(chunk_id=chunk["chunk_id"], final_ids=ids, unresolved=[], numeric_dispositions=[],
                first_pass=decision, second_pass=decision)


def compact_review_rows(rows):
    return [dict(block=key, **row) for key, row in rows.items()]


class ExtractionQuality(unittest.TestCase):
    def test_only_a_calendar_year_before_nian_is_a_date(self):
        cases = {
            # An integer before 年 that is not a calendar year is a duration the model must judge.
            "经过5年": ["5"], "经过5 年": ["5"], "为期 10 年": ["10"], "规划期限为15年": ["15"], "15年期限": ["15"],
            "25年": ["25"], "经过3、5年": ["3", "5"], "周期为5—10年": ["5—10"], "投资300、5年内建成": ["300", "5"],
            # Calendar years, year lists, year ranges, ordinals and the other date words stay positions.
            "2025年": [], "2025 年": [], "２０２５年": [], "2024、2025年": [], "2021—2025年": [], "2024—25年": [],
            "2024/25年": [], "第5年": [], "第 5 年": [], "第3、5年": [], "2025年5月": [], "8、9月": [],
            "3、4季度": [], "90年代": [], "增长4，2025年": ["4"], "增长4，２０２５年": ["4"],
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                spans = validate.numeric_spans({"kind": "paragraph", "text": text})
                self.assertEqual([token for _, _, token in spans], expected)

    def test_listed_number_keeps_its_whole_magnitude_unit_through_extraction(self):
        level = next(key for key, subtype in contracts.COMPACT_SUBTYPES.items() if subtype == "水平数据")
        cases = (("2025 年港口货物总吞吐量突破 1.1 亿吨。", "1.1", "亿吨", "1.1 亿吨"),
                 ("2026 年人均GDP 为5.1万美元。", "5.1", "万美元", "5.1万美元"),
                 ("哈利法港远期规划吞吐能力 1500 万标准箱。", "1500", "万标准箱", "1500 万标准箱"))
        for text, value, unit, literal in cases:
            with self.subTest(literal=literal):
                document = ingest.parse_document(text.encode("utf-8"), "sources/port.txt")
                chunk, = document["chunks"]
                start, _end, token = validate.numeric_spans(chunk)[-1]
                payload = dict(chunks=[chunk], adjacent=[], human_feedback=[], validation_feedback={}, first=[],
                               numeric_tokens={"1": dict(chunk_id=chunk["chunk_id"], start=start, token=token)})
                # Live shape: the model picks the listed number and writes the whole printed unit.
                atom = dict(source_id="n1", claim=text, subjects=["指标"], why="水平", relation_anchors=[],
                            details=[{"field": "unit", "value": unit}, {"field": "value_literal", "value": literal}],
                            **{"class": level})
                response = {"reviews": compact_review_rows({"1": dict(reason="Checked", edits=[dict(op="add", atom=atom)])})}
                with patch.object(protocol.host, "model", return_value=response):
                    result = protocol.compact_atom_call(contracts.REVIEW_PROMPT, payload, api_key="test-key",
                                                        model_name="deepseek-flash", reasoning_effort="none",
                                                        provider="deepseek")
                completed, = result["reviews"][chunk["chunk_id"]]["add"]
                checked, = passes_mod.attach_candidates([completed], document, {chunk["chunk_id"]: chunk},
                                                        "港口").values()
                self.assertEqual((checked["value"], checked["unit"], checked["value_literal"]),
                                 (value, unit, literal))

    def test_forecast_candidate_clues_are_limited_to_the_value_clause(self):
        quote = '预计 2027 年该行业贡献约 5 个百分点。'
        base = dict(quote=quote, value_literal='5 个百分点', quote_start=0,
                    value_start=quote.index('5'), information_type='事实数据',
                    summary='该行业贡献约 5 个百分点')
        self.assertIn('预计', validate.forecast_candidate_issue(base))
        forecast = dict(base, information_type='预测/估计数据', summary='预计 2027 年贡献约 5 个百分点')
        self.assertIsNone(validate.forecast_candidate_issue(forecast))
        self.assertIn('预计', validate.forecast_candidate_issue(dict(forecast, summary='2027 年贡献约 5 个百分点')))
        other = '预计会议召开，GDP 增长 3%。'
        self.assertIsNone(validate.forecast_candidate_issue(dict(base, quote=other, value_literal='3%',
            value_start=other.index('3%'), summary='GDP 增长 3%')))
        english = 'Output WILL reach 5% in 2027.'
        self.assertIn('will', validate.forecast_candidate_issue(dict(base, quote=english, value_literal='5%',
            value_start=english.index('5%'), summary='Output reaches 5%')))

    def test_extraction_prompt_requires_the_source_unit_without_teaching_normalization(self):
        fields = contracts.COMPACT_ATOM_FIELDS
        self.assertIn("Give a unit for every numeric claim, in the source's own words", fields)
        self.assertIn("Never translate or convert it", fields)
        self.assertNotIn('literal "0.2 percent", unit %', fields)

    def test_retry_request_asks_for_source_language_and_first_request_does_not_change(self):
        chunk = dict(chunk_id="CH" + "1" * 24, location="p1", kind="paragraph", text="GDP reached 1.9 trillion dirhams.")
        seen = []

        def respond(prompt, request, **_options):
            seen.append(prompt)
            return dict(reasons={"1": "x"}, evidence=[])

        for feedback in ({}, {chunk["chunk_id"]: "unit not supported by literal/quoted unit context"}):
            payload = dict(target=[chunk], adjacent=[], human_feedback=[], validation_feedback=feedback)
            with patch.object(protocol.host, "model", side_effect=respond):
                protocol.compact_atom_call(contracts.EXTRACT_PROMPT, payload, api_key="test-key",
                                           model_name="deepseek-flash", reasoning_effort="none")
        self.assertNotIn("source language", seen[0])
        self.assertIn("Write claim in the source language", seen[1])

    def test_subscription_first_extraction_request_asks_for_source_language(self):
        chunk = dict(chunk_id="CH" + "1" * 24, location="p1", kind="paragraph", text="GDP reached 1.9 trillion dirhams.")
        payload = dict(target=[chunk], adjacent=[], human_feedback=[], validation_feedback={})
        for service, module in (("chatgpt", protocol.chatgpt), ("claude", protocol.claude)):
            with self.subTest(service=service), patch.object(
                    module, "generate", return_value=dict(reasons={"1": "x"}, evidence=[])) as generate:
                protocol.compact_atom_call(contracts.EXTRACT_PROMPT, payload, service=service,
                                           model_name="model", reasoning_effort="medium")
                self.assertIn("Write claim in the source language", generate.call_args.args[0])

    def test_saved_html_table_unit_is_supported_only_by_its_quoted_anchor(self):
        document = ingest.parse_document(
            b"<p>Units: %</p><table><tr><th>Year</th><th>Growth</th></tr>"
            b"<tr><td>2025</td><td>7.1</td></tr></table>", "sources/table.html")
        declaration, _, row = document["chunks"]
        blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
        raw = raw_atom(row, row["text"], "7.1", unit="%", relation_anchors=[
            dict(chunk_id=declaration["chunk_id"], quote="%", quote_start=declaration["text"].index("%"))])
        atom, = passes_mod.attach_candidates([raw], document, blocks, "HTML 表格").values()
        self.assertEqual(validate.atom_issues(document, atom, row, blocks), [])
        self.assertFalse(common.unit_doubt(atom))
        self.assertTrue(common.unit_doubt(dict(atom, relation_anchors=[])))

    def test_docx_visual_transcription_keeps_reading_position(self):
        from PIL import Image

        png = io.BytesIO()
        Image.new("RGB", (2, 2), "white").save(png, format="PNG")
        raw = io.BytesIO()
        with ZipFile(raw, "w") as archive:
            archive.writestr("word/document.xml", """
                <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                    xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
                    xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><w:body>
                <w:p><w:r><w:t>Emirates NBD:</w:t></w:r></w:p>
                <w:p><w:r><w:t>预计年底达到430万桶。</w:t></w:r></w:p>
                <w:p><w:r><w:drawing><a:blip r:embed="img"/></w:drawing></w:r></w:p>
                <w:p><w:r><w:t>世界银行：</w:t></w:r></w:p>
                </w:body></w:document>""")
            archive.writestr("word/_rels/document.xml.rels",
                             '<Relationships><Relationship Id="img" Type="test/image" Target="media/image1.png"/></Relationships>')
            archive.writestr("word/media/image1.png", png.getvalue())
        data = raw.getvalue()
        image, = ingest.images(data)
        adapter = dict(source_hash=ingest.digest(data), images=[dict(
            location=image[0]["location"], media_hash=image[0]["media_hash"], status="transcribed",
            method="visual_transcription", review_note="已核对", text="| 指标 | 阿联酋 |\n| --- | --- |\n| 2026年底石油日产量 | 430万桶 |")])
        record = ingest.parse_document(data, "sources/report.docx", adapter)
        self.assertEqual(record["parse_version"], "docx-6")
        kinds = [(c["kind"], c["text"][:6]) for c in record["chunks"]]
        self.assertEqual([k for k, _ in kinds], ["heading", "paragraph", "visual_transcription", "heading"])
        visual = record["chunks"][2]
        self.assertEqual(validate.section_heading(record["chunks"], visual["chunk_id"])["text"], "Emirates NBD:")
        context = batches_mod.required_context(record["chunks"])
        self.assertIn(0, context[2])

    def test_researcher_confirmation_completes_only_the_exact_unparsed_list(self):
        raw = unparsed_layout_document()
        partial = ingest.parse_document(raw, "sources/layout.docx")
        self.assertEqual(partial["parse_status"], "partial")
        self.assertIn("unscanned pictures: word/media/background.png", partial["issues"])
        adapter = confirmation_adapter(raw, partial["issues"])

        confirmed = ingest.parse_document(raw, "sources/layout.docx", adapter)
        self.assertEqual((confirmed["parse_status"], confirmed["issues"]), ("parsed", []))
        self.assertEqual(confirmed["confirmation"], adapter["confirmation"])
        validate.validate_parse(confirmed)

        stale = ingest.parse_document(raw, "sources/layout.docx", confirmation_adapter(raw, partial["issues"][:-1]))
        self.assertEqual(stale["parse_status"], "partial")
        self.assertNotIn("confirmation", stale)

        changed = ingest.parse_document(unparsed_layout_document("修订后的正文。"), "sources/layout.docx", adapter)
        self.assertEqual(changed["parse_status"], "failed")
        self.assertIn("adapter hash mismatch", changed["issues"][0])

    def test_unreviewed_picture_cannot_be_confirmed_away(self):
        raw = unparsed_layout_document(drawing=True)
        partial = ingest.parse_document(raw, "sources/layout.docx")
        self.assertTrue(any(issue.startswith("unresolved visual: ") for issue in partial["issues"]))
        record = ingest.parse_document(raw, "sources/layout.docx", confirmation_adapter(raw, partial["issues"]))
        self.assertEqual(record["parse_status"], "partial")

    def test_confirmation_also_applies_to_an_incomplete_web_page_file(self):
        raw = "<html><body><h1>报告</h1><p>石油产量增加。</p><img src='chart.png'></body></html>".encode()
        partial = ingest.parse_document(raw, "sources/page.html")
        self.assertEqual(partial["parse_status"], "partial")
        record = ingest.parse_document(raw, "sources/page.html", confirmation_adapter(raw, partial["issues"]))
        self.assertEqual(record["parse_status"], "parsed", record["issues"])
        validate.validate_parse(record)

    def test_unparsed_content_is_described_in_chinese_categories(self):
        self.assertEqual(
            ingest.describe_issue("word/header2.xml: complex content needs review: gridSpan, instrText, fldSimple"),
            "页眉：域代码（只保留显示结果）、合并单元格（行列对应可能错位）")
        self.assertEqual(ingest.describe_issue("unscanned pictures: word/media/image1.png, word/media/image8.jpeg"),
                         "未扫描的图片文件（不进入图片核对）：word/media/image1.png, word/media/image8.jpeg")
        self.assertEqual(ingest.describe_issue("HTML 包含需要人工核对的媒体内容"), "HTML 包含需要人工核对的媒体内容")

    def test_table_row_header_anchor_is_found_across_segments(self):
        first, second = visual_chunks()
        quote = "| 房地产业 | -2.5% | 11.8% |"
        header = validate.table_header(second, ROWS.index(quote), [first, second])
        self.assertEqual(header, dict(chunk_id="CHhead", quote="| 行业 | 实际增速 | GDP占比 |", quote_start=0))
        self.assertIsNone(validate.table_header(first, 0, [first, second]))
        self.assertIsNone(validate.table_header(first, HEADER.index("| ---"), [first, second]))
        table = dict(chunk_id="CHt2", kind="table_row", text="Oil | 4%", location="word/document.xml/body/5/row 2")
        top = dict(chunk_id="CHt1", kind="table_row", text="Indicator | Change", location="word/document.xml/body/5/row 1")
        self.assertEqual(validate.table_header(table, 0, [top, table]),
                         dict(chunk_id="CHt1", quote="Indicator | Change", quote_start=0))
        self.assertIsNone(validate.table_header(top, 0, [top, table]))

    def test_header_scan_stops_at_first_numeric_data_row(self):
        formats = (('table_row', lambda n: f'word/document.xml/body/5/row {n}', ' | '),
                   ('csv_row', lambda n: f'Sheet!A{n}:C{n}', ','),
                   ('csv_row', lambda n: f'line {n}', ','),
                   ('tsv_row', lambda n: f'line {n}', '\t'),
                   ('csv_row', lambda n: f'page 1/table 1/row {n}', ','),
                   ('line', lambda n: f'line {n}', '|'))
        scenarios = (
            ([['Item', 'Amount'], ['A', '1', '2'], ['B', '3', '4']], None),
            ([['', '', ''], ['A', '1', '2'], ['B', '3', '4']], None),
            ([['Title', '', ''], ['Item', 'Amount', 'Rate'], ['A', '1', '2']], 1),
            ([['Item', '2025', '2026E'], ['A', '1', '2']], 0),
            ([['Title', '', ''], ['Unit', '', ''], ['Item', '2025年', '2026E'], ['A', '1', '2']], 2),
            ([['Group', 'Amount'], ['Item', 'North', 'South'], ['A', '1', '2']], 1),
            ([['Item', 'Amount', 'Rate'], ['A', '1', '2']], 0),
        )
        for kind, location, sep in formats:
            for entries, expected in scenarios:
                with self.subTest(kind=kind, location=location(1), entries=entries):
                    def render(cells):
                        return '| ' + ' | '.join(cells) + ' |' if kind == 'line' else sep.join(cells)
                    rows = [dict(chunk_id=f'c{i}', kind=kind, location=location(i + 1), text=render(cells))
                            for i, cells in enumerate(entries)]
                    header = validate.table_header(rows[-1], 0, rows)
                    self.assertEqual(header and header['chunk_id'], None if expected is None else f'c{expected}')
        for value in ('1,234', '1 234.5', '1\u00a0234', '-2.5%', '(1,234)', '５％'):
            with self.subTest(value=value):
                rows = [dict(chunk_id='h', kind='table_row', location='table/row 1', text='Item | Amount'),
                        dict(chunk_id='a', kind='table_row', location='table/row 2', text=f'A | {value} | N/A'),
                        dict(chunk_id='b', kind='table_row', location='table/row 3', text='B | 3 | 4')]
                self.assertIsNone(validate.table_header(rows[-1], 0, rows))

        rows = [dict(chunk_id=f'c{i}', kind='table_row', location=f'table/row {i+1}',
                     text='Item | Amount' if i == 0 else f'Product {i} | {i} | {i+1}')
                for i in range(30)]
        self.assertIn(0, batches_mod.table_context(rows)[29])
        self.assertIsNone(validate.table_header(rows[-1], 0, rows))

    def test_missing_reliable_header_does_not_require_anchor(self):
        rows = [dict(chunk_id='h', kind='table_row', location='table/row 1', text='Item | Amount'),
                dict(chunk_id='a', kind='table_row', location='table/row 2', text='A | 1 | 2'),
                dict(chunk_id='b', kind='table_row', location='table/row 3', text='B | 3 | 4')]
        document = dict(source='sources/report.docx', source_hash='sha256:' + '0' * 64, chunks=rows)
        visible = {row['chunk_id']: row for row in rows}
        atom, = passes_mod.attach_candidates([raw_atom(rows[-1], rows[-1]['text'], '3', unit='unknown')],
                                             document, visible, 'Report').values()
        for anchors in ([], [dict(chunk_id='h', quote=rows[0]['text'], quote_start=0)]):
            issues = validate.atom_issues(document, dict(atom, relation_anchors=anchors), rows[-1], visible)
            self.assertNotIn('table row evidence requires its exact header row anchor', issues)
        self.assertEqual(atom['relation_anchors'], [])

    def test_batch_table_context_keeps_preamble_across_formats_and_blank_rows(self):
        formats = (
            ("table_row", lambda n: f"word/document.xml/body/5/row {n}", " | "),
            ("csv_row", lambda n: f"Sheet!A{n}:B{n}", ","),
            ("csv_row", lambda n: f"line {n}", ","),
            ("csv_row", lambda n: f"page 1/table 1/row {n}", ","),
            ("line", lambda n: f"line {n}", " | "),
            ("csv_row", lambda n: f"HTML block {n} (tr)", ","),
        )
        for kind, location, separator in formats:
            with self.subTest(kind=kind, location=location(1)):
                texts = ["Table title", "Unit: tonnes", separator.join(["Item", "Amount"])]
                texts += [separator.join([f"Product {n}", str(n)]) for n in range(5, 35)]
                rows = [dict(chunk_id=f"c{i}", kind=kind, location=location(n),
                             text=(f"| {text} |" if kind == "line" else text))
                        for i, (n, text) in enumerate(zip([1, 2, 3, *range(5, 35)], texts))]
                context = batches_mod.table_context(rows)
                self.assertTrue({0, 1, 2} <= context[len(rows)-1])
                self.assertLess(len(context[len(rows)-1]), 12)
                self.assertEqual(validate.table_header(rows[-1], 0, rows)["chunk_id"], "c2")
                batches = list(batches_mod.batch_context(rows, output_limit=250))
                self.assertGreater(len(batches), 1)
                last = next(group + adjacent for _, _, group, adjacent in batches if rows[-1] in group)
                self.assertTrue({"c0", "c1", "c2"} <= {row["chunk_id"] for row in last})

    def test_sparse_batch_uses_complete_table_identity_for_header(self):
        formats = (("csv_row", lambda n: f"line {n}", ","),
                   ("tsv_row", lambda n: f"line {n}", "\t"),
                   ("csv_row", lambda n: f"Sheet!A{n}:B{n}", ","),
                   ("line", lambda n: f"line {n}", " | "))
        for kind, location, sep in formats:
            with self.subTest(kind=kind, location=location(1)):
                rows = [dict(chunk_id=f"c{i}", kind=kind, location=location(i + 1),
                             text=(f"| {a} | {b} |" if kind == 'line' else f"{a}{sep}{b}"))
                        for i, (a, b) in enumerate([('Item', 'Amount')] +
                                                   [(f'Product {n}', str(100+n)) for n in range(1, 31)])]
                visible = {r['chunk_id']: r for r in rows[:8] + rows[23:]}
                target = rows[-1]
                atom = dict(quote=target['text'], quote_start=0, value='130',
                            value_start=target['text'].index('130'), value_literal='130',
                            indicator='unknown', relation_anchors=[])
                passes_mod.attach_source_context(atom, target, rows, visible)
                self.assertEqual(atom['indicator'], 'unknown')
                self.assertEqual(atom['relation_anchors'][0]['chunk_id'], 'c0')
                atom.update(indicator='unknown', relation_anchors=[])
                passes_mod.attach_source_context(atom, target, rows, {r['chunk_id']: r for r in rows[23:]})
                self.assertEqual(atom['indicator'], 'unknown')
                self.assertEqual(atom['relation_anchors'], [])

    def test_header_indicator_inference_keeps_main_scope(self):
        formats = (
            ('csv_row', lambda n: f'Sheet!A{n}:B{n}', ',', 'Q1'),
            ('csv_row', lambda n: f'line {n}', ',', 'Category'),
            ('tsv_row', lambda n: f'line {n}', '\t', 'Q1'),
            ('csv_row', lambda n: f'page 1/table 1/row {n}', ',', 'Category'),
            ('line', lambda n: f'line {n}', '|', 'Q1'),
        )
        for kind, location, sep, label in formats:
            with self.subTest(kind=kind, location=location(1)):
                fmt = lambda a, b: f'| {a} | {b} |' if kind == 'line' else f'{a}{sep}{b}'
                rows = [dict(chunk_id='h', kind=kind, location=location(1), text=fmt('Item', label)),
                        dict(chunk_id='d', kind=kind, location=location(2), text=fmt('Oil', '130'))]
                atom = dict(quote=rows[1]['text'], quote_start=0, value='130',
                            value_start=rows[1]['text'].index('130'), value_literal='130',
                            indicator='unknown', relation_anchors=[])
                passes_mod.attach_source_context(atom, rows[1], rows, {r['chunk_id']: r for r in rows})
                self.assertEqual(atom['indicator'], 'unknown')
                self.assertEqual(atom['relation_anchors'][0]['chunk_id'], 'h')
                self.assertIn(0, batches_mod.table_context(rows)[1])

        for title, header, expected in (('Item | Amount', None, 'Amount'),
                                        ('Year | ', 'Item | Dubai', 'unknown')):
            with self.subTest(title=title):
                rows = [dict(chunk_id='h', kind='table_row', location='word/document.xml/body/1/row 1', text=title)]
                if header:
                    rows.append(dict(chunk_id='h2', kind='table_row', location='word/document.xml/body/1/row 2', text=header))
                rows.append(dict(chunk_id='d', kind='table_row', location=f'word/document.xml/body/1/row {len(rows)+1}', text='Oil | 130'))
                atom = dict(quote=rows[-1]['text'], quote_start=0, value='130', value_start=6,
                            value_literal='130', indicator='unknown', relation_anchors=[])
                passes_mod.attach_source_context(atom, rows[-1], rows, {r['chunk_id']: r for r in rows})
                self.assertEqual(atom['indicator'], expected)
                self.assertEqual(atom['relation_anchors'][0]['chunk_id'], 'h2' if header else 'h')

        text = '| Item | Amount |\n| --- | --- |\n| Oil | 130 |'
        chunk = dict(chunk_id='v', kind='visual_transcription', location='image 1', text=text)
        quote = '| Oil | 130 |'
        atom = dict(quote=quote, quote_start=text.index(quote), value='130', value_start=text.index('130'),
                    value_literal='130', indicator='unknown', relation_anchors=[])
        passes_mod.attach_source_context(atom, chunk, [chunk], {'v': chunk})
        self.assertEqual(atom['indicator'], 'Amount')
        self.assertEqual(atom['relation_anchors'][0]['quote'], '| Item | Amount |')

    def test_new_header_formats_do_not_infer_geography(self):
        for kind, locations, separator in (
            ('csv_row', ('line 1', 'line 2'), ','),
            ('table_row', ('word/document.xml/body/1/row 2', 'word/document.xml/body/1/row 3'), ' | '),
        ):
            with self.subTest(kind=kind):
                preamble = ([dict(chunk_id='top', kind='table_row', location='word/document.xml/body/1/row 1',
                                  text='Region | ')] if kind == 'table_row' else [])
                head = dict(chunk_id='h', kind=kind, location=locations[0], text='Item' + separator + 'Dubai')
                data = dict(chunk_id='d', kind=kind, location=locations[1], text='Oil' + separator + '130')
                seed = dict(chunk_id='s', kind='paragraph', location='line 9', text='Dubai is a place.')
                atoms = [dict(id='seed', chunk_id='s', quote=seed['text'], quote_start=0,
                              summary='Dubai', geography='Dubai', value=None, relation_anchors=[]),
                         dict(id='data', chunk_id='d', quote=data['text'], quote_start=0,
                              summary='Oil', geography='unknown', value='130',
                              value_start=data['text'].index('130'), value_literal='130', relation_anchors=[])]
                result = passes_mod.inherit_document_context(dict(chunks=preamble + [head, data, seed]),
                                                              dict(evidence=atoms, reviews=[]))
                self.assertEqual(result['evidence'][1]['geography'], 'unknown')

    def test_new_headers_keep_literal_year_but_do_not_classify_forecasts(self):
        for label, period in (('2026', '2026'), ('2027f', '2027f')):
            with self.subTest(label=label):
                head = dict(chunk_id='h', kind='csv_row', location='line 1', text='Item,' + label)
                data = dict(chunk_id='d', kind='csv_row', location='line 2', text='Oil,130')
                atom = dict(quote=data['text'], quote_start=0, value='130', value_start=4,
                            value_literal='130', indicator='unknown', reference_period='unknown',
                            information_type='事实数据', information_subtype='水平数据',
                            classification_reason='Printed value', relation_anchors=[])
                passes_mod.attach_source_context(atom, data, [head, data], {'h': head, 'd': data})
                self.assertEqual(atom['indicator'], 'unknown')
                self.assertEqual(atom['reference_period'], period)
                self.assertEqual(atom['information_type'], '事实数据')
                self.assertEqual(atom['relation_anchors'][0]['chunk_id'], 'h')

    def test_table_value_cells_are_headed_data_cells(self):
        first, second = visual_chunks()
        chunks = [first, second]
        self.assertTrue(validate.table_value_cell(second, ROWS.index("11.8"), chunks))
        self.assertFalse(validate.table_value_cell(first, HEADER.index("GDP"), chunks))  # header row
        labelled = dict(second, text="| 2026年 | 4.4 |\n")
        self.assertFalse(validate.table_value_cell(labelled, labelled["text"].index("2026"), [first, labelled]))
        top = dict(chunk_id="CHt1", kind="table_row", text="Indicator | 2027f", location="word/document.xml/body/5/row 1")
        row = dict(chunk_id="CHt2", kind="table_row", text="Oil 2026 | 4.4", location="word/document.xml/body/5/row 2")
        self.assertTrue(validate.table_value_cell(row, row["text"].index("4.4"), [top, row]))
        self.assertFalse(validate.table_value_cell(row, row["text"].index("2026"), [top, row]))
        self.assertFalse(validate.table_value_cell(top, top["text"].index("2027"), [top, row]))

    def test_repeated_header_in_one_image_starts_a_new_table(self):
        text = ("| 指标 | 2025 |\n| --- | --- |\n| GDP | 4.1 |\n"
                "| 指标 | 2026 |\n| --- | --- |\n| GDP | 5.2 |\n")
        chunk = dict(chunk_id="CHv", kind="visual_transcription", text=text, location=f"{IMAGE}/chars 1-{len(text)}")
        second = text.index("| 指标 | 2026 |")
        self.assertIsNone(validate.table_header(chunk, second, [chunk]))
        self.assertFalse(validate.table_value_cell(chunk, text.index("2026"), [chunk]))
        self.assertEqual(validate.table_header(chunk, text.index("| GDP | 5.2 |"), [chunk]),
                         dict(chunk_id="CHv", quote="| 指标 | 2026 |", quote_start=second))
        head = "| 指标 | 2027 |\n"
        rest = "| --- | --- |\n| GDP | 6.0 |\n"
        first = dict(chunk_id="CHa", kind="visual_transcription", text=head, location=f"{IMAGE}/chars 1-{len(head)}")
        tail = dict(chunk_id="CHb", kind="visual_transcription", text=rest,
                    location=f"{IMAGE}/chars {len(head)+1}-{len(head)+len(rest)}")
        self.assertIsNone(validate.table_header(first, 0, [first, tail]))
        self.assertEqual(validate.table_header(tail, rest.index("| GDP"), [first, tail]),
                         dict(chunk_id="CHa", quote="| 指标 | 2027 |", quote_start=0))

    def test_host_attaches_header_and_validator_requires_it(self):
        first, second = visual_chunks()
        document = dict(source="sources/report.docx", source_hash="sha256:" + "0" * 64, chunks=[first, second])
        visible = {"CHhead": first, "CHrows": second}
        atom, = passes_mod.attach_candidates([raw_atom(second, "| 房地产业 | -2.5% | 11.8% |", "11.8%")],
                                      document, visible, "Report").values()
        self.assertIn(dict(chunk_id="CHhead", quote="| 行业 | 实际增速 | GDP占比 |", quote_start=0), atom["relation_anchors"])
        self.assertEqual(validate.atom_issues(document, atom, second, visible), [])
        self.assertEqual(validate.display_quote(atom), "行业：房地产业；实际增速：-2.5%；GDP占比：11.8%")
        stripped = dict(atom, relation_anchors=[])
        self.assertIn("table row evidence requires its exact header row anchor",
                      validate.atom_issues(document, stripped, second, visible))
        self.assertEqual(validate.display_quote(stripped), "房地产业；-2.5%；11.8%")
        own_row = dict(chunk_id="CHrows", quote=atom["quote"], quote_start=atom["quote_start"])
        self.assertEqual(validate.display_quote(dict(atom, relation_anchors=[own_row, *atom["relation_anchors"]])),
                         "行业：房地产业；实际增速：-2.5%；GDP占比：11.8%")
        docx = dict(quote="Oil | 4%", relation_anchors=[dict(chunk_id="CHt1", quote="Indicator | Change", quote_start=0)])
        self.assertEqual(validate.display_quote(docx), "Indicator：Oil；Change：4%")
        other = dict(chunk_id="CHt3", quote="Gas | 5%", quote_start=0)
        self.assertEqual(validate.display_quote(dict(docx, relation_anchors=[*docx["relation_anchors"], other])), "Oil；4%")
        self.assertEqual(validate.display_quote(dict(quote="普通正文", relation_anchors=[])), "普通正文")

    def test_year_column_header_supplies_unknown_reference_period(self):
        text = "| 指标 | 2026e | 2027f |\n| --- | --- | --- |\n| CPI通胀率 | 2.7 | 1.8 |"
        chunk = dict(chunk_id="CHwb", kind="visual_transcription", text=text, location=IMAGE)
        document = dict(source="sources/report.docx", source_hash="sha256:" + "0" * 64, chunks=[chunk])
        row = "| CPI通胀率 | 2.7 | 1.8 |"
        raw = dict(raw_atom(chunk, row, "1.8"), unit="unknown", reference_period="unknown",
                   summary="CPI通胀率预测为1.8", information_type="预测/估计数据", information_subtype="预测数据")
        raw["value_start"] = text.index(row) + row.rindex("1.8")
        atom, = passes_mod.attach_candidates([raw], document, {"CHwb": chunk}, "Report").values()
        self.assertEqual(atom["reference_period"], "2027f")
        self.assertEqual((atom["value_min"], atom["value_max"]), (1.8, 1.8))
        self.assertEqual(validate.atom_issues(document, atom, {"CHwb": chunk}["CHwb"], {"CHwb": chunk}), [])
        self.assertEqual(atom["indicator"], "CPI通胀率")
        regional = "| 地区 | 2023年 | 2024年 |\n| --- | --- | --- |\n| 北京 | 5.2 | 5.0 |"
        chunk = dict(chunk_id="CHrg", kind="visual_transcription", text=regional, location=IMAGE)
        row = "| 北京 | 5.2 | 5.0 |"
        raw = dict(raw_atom(chunk, row, "5.0"), unit="unknown", reference_period="unknown", summary="北京2024年为5.0")
        raw["value_start"] = regional.index(row) + row.rindex("5.0")
        atom, = passes_mod.attach_candidates([raw], dict(document, chunks=[chunk]), {"CHrg": chunk}, "Report").values()
        self.assertEqual((atom["reference_period"], atom["indicator"]), ("2024年", "unknown"))

    def test_institution_and_publication_date_anchor_to_section_heading(self):
        heading = dict(chunk_id="CHh", kind="heading", text="IMF：2026年10月《世界经济展望》", location="word/document.xml/body/73")
        text = "预计2027年通胀率降至2.5%。"
        body = dict(chunk_id="CHb", kind="paragraph", text=text, location="word/document.xml/body/74")
        document = dict(source="sources/report.docx", source_hash="sha256:" + "0" * 64, chunks=[heading, body])
        visible = {"CHh": heading, "CHb": body}
        raw = dict(chunk_id="CHb", quote=text, quote_start=0, summary="IMF预计2027年阿联酋通胀率降至2.5%",
                   subjects=["通胀率"], information_type="预测/估计数据", information_subtype="预测数据",
                   classification_reason="机构预测", reference_period="2027年", value="2.5", unit="%",
                   value_literal="2.5%", value_start=text.index("2.5%"),
                   original_institution="IMF", publication_date="2026年10月")
        atom, = passes_mod.attach_candidates([raw], document, visible, "Report").values()
        self.assertEqual((atom["original_institution"], atom["publication_date"]), ("IMF", "2026年10月"))
        self.assertIn(dict(chunk_id="CHh", quote=heading["text"], quote_start=0), atom["relation_anchors"])
        self.assertEqual(validate.atom_issues(document, atom, body, visible), [])
        translated, = passes_mod.attach_candidates([dict(raw, original_institution="国际货币基金组织")],
                                            document, visible, "Report").values()
        self.assertIsNone(translated["original_institution"])
        unanchored = dict(atom, relation_anchors=[])
        issues = validate.atom_issues(document, unanchored, body, visible)
        self.assertIn("original_institution must be printed in the quote or a relation anchor such as the section heading", issues)
        self.assertIn("publication_date must be printed in the quote or a relation anchor such as the section heading", issues)
        cited = dict(chunk_id="CHc", kind="paragraph", text="报告引用摩根大通预测，预计2026年阿联酋经济收缩4%。",
                     location="word/document.xml/body/76")
        record = dict(raw, chunk_id="CHc", quote=cited["text"], value="4", value_literal="4%",
                      value_start=cited["text"].index("4%"), original_institution="摩根大通", publication_date=None,
                      reference_period="2026年", summary="摩根大通预计2026年阿联酋经济收缩4%")
        atom, = passes_mod.attach_candidates([record], dict(document, chunks=[heading, body, cited]),
                                      dict(visible, CHc=cited), "Report").values()
        self.assertEqual(atom["original_institution"], "摩根大通")
        self.assertEqual(atom["attribution"], "IMF")
        self.assertEqual(atom["relation_anchors"], [dict(chunk_id="CHh", quote=heading["text"], quote_start=0)])

    def test_duplicate_summary_in_one_block_is_flagged_for_review(self):
        text = "阿联酋将基准利率从3.65%提高到3.9%。"
        chunk = dict(chunk_id="CHr", kind="paragraph", text=text, location="word/document.xml/body/15")
        document = dict(source="sources/report.docx", source_hash="sha256:" + "0" * 64, chunks=[chunk])
        rows = [dict(chunk_id="CHr", quote=text, quote_start=0, summary="阿联酋基准利率从3.65%提高到3.9%。",
                     subjects=["基准利率"], information_type="事实数据", information_subtype="变化数据",
                     classification_reason="利率调整", reference_period="unknown", value=v, unit="%",
                     value_literal=v + "%", value_start=text.index(v + "%")) for v in ("3.65", "3.9")]
        atoms = list(passes_mod.attach_candidates(rows, document, {"CHr": chunk}, "Report").values())
        self.assertEqual(validate.duplicate_summaries(atoms), {a["id"] for a in atoms})
        distinct = [dict(atoms[0], summary="阿联酋基准利率调整前为3.65%"), dict(atoms[1], summary="阿联酋基准利率提高到3.9%")]
        self.assertEqual(validate.duplicate_summaries(distinct), set())
        other = dict(atoms[1], chunk_id="CHother")
        self.assertEqual(validate.duplicate_summaries([atoms[0], other]), set())

    def test_document_context_inherits_heading_institution_and_unique_place(self):
        heading = dict(chunk_id="CHh", kind="heading", text="惠誉评级：", location="word/document.xml/body/29")
        first = dict(chunk_id="CHa", kind="paragraph", text="惠誉预计2026年阿联酋实际GDP仅增长0.5%。", location="word/document.xml/body/30")
        second = dict(chunk_id="CHb", kind="paragraph", text="迪拜经济收缩近5%，阿曼与沙特均放缓。", location="word/document.xml/body/31")
        other = dict(chunk_id="CHo", kind="heading", text="贸易、信贷与工业生产：海湾经济", location="word/document.xml/body/58")
        third = dict(chunk_id="CHc", kind="paragraph", text="报告认为海湾经济正逐步摆脱冲击。", location="word/document.xml/body/59")
        document = dict(chunks=[heading, first, second, other, third])
        base = dict(relation_anchors=[], geography="unknown", original_institution=None)
        number = lambda chunk, literal: dict(value=literal.rstrip("%"), value_literal=literal, value_start=chunk["text"].index(literal))
        evidence = [dict(base, id="E1", summary="E1", chunk_id="CHa", quote=first["text"], quote_start=0, original_institution="惠誉",
                         geography="阿联酋"),
                    dict(base, id="E2", summary="E2", chunk_id="CHa", quote=first["text"], quote_start=0, **number(first, "0.5%")),
                    dict(base, id="E3", summary="E3", chunk_id="CHb", quote=second["text"], quote_start=0, geography="沙特"),
                    dict(base, id="E4", summary="E4", chunk_id="CHb", quote=second["text"], quote_start=0, **number(second, "5%")),
                    dict(base, id="E5", summary="E5", chunk_id="CHc", quote=third["text"], quote_start=0)]
        review = dict(chunk_id="CHa", review_receipt="0" * 64, first_pass={}, second_pass={}, final_ids=["E1", "E2"])
        result = passes_mod.inherit_document_context(document, dict(evidence=evidence, reviews=[review]))
        rows = {row["id"]: row for row in result["evidence"]}
        self.assertEqual(rows["E2"]["original_institution"], "惠誉")
        self.assertIn(dict(chunk_id="CHh", quote="惠誉评级：", quote_start=0), rows["E2"]["relation_anchors"])
        self.assertEqual(rows["E2"]["geography"], "阿联酋")
        self.assertEqual(rows["E4"]["geography"], "unknown")  # the value's clause names only 迪拜, which is not a known place
        self.assertIsNone(rows["E5"]["original_institution"])
        self.assertEqual(result["reviews"][0]["review_receipt"],
                         validate.review_record_hash(review, [rows["E1"], rows["E2"]]))
        self.assertIsNone(evidence[1]["original_institution"])

    def test_document_context_inherits_located_attribution_institution(self):
        heading = dict(chunk_id="CHh", kind="heading", text="CaixaBank:", location="word/document.xml/body/8")
        first = dict(chunk_id="CHa", kind="paragraph", text="CaixaBank认为阿联酋经济韧性较强。", location="word/document.xml/body/9")
        second = dict(chunk_id="CHb", kind="paragraph", text="非石油部门增长4.5%。", location="word/document.xml/body/10")
        document = dict(chunks=[heading, first, second])
        evidence = [dict(id="E1", chunk_id="CHa", quote=first["text"], quote_start=0, relation_anchors=[], summary="a",
                         original_institution=None, attribution="CaixaBank"),
                    dict(id="E2", chunk_id="CHb", quote=second["text"], quote_start=0, relation_anchors=[], summary="b",
                         original_institution=None, attribution=None, value="4.5", geography="阿联酋")]
        result = passes_mod.inherit_document_context(document, dict(evidence=evidence, reviews=[]))
        rows = {row["id"]: row for row in result["evidence"]}
        self.assertEqual((rows["E1"]["original_institution"], rows["E2"]["original_institution"]), ("CaixaBank", "CaixaBank"))

    def test_report_heading_supplies_publication_date_for_its_institution(self):
        heading = dict(chunk_id="CHh", kind="heading", text="世界银行：2026年10月中东北非经济展望", location="word/document.xml/body/1")
        first = dict(chunk_id="CHa", kind="paragraph", text="世界银行预计阿联酋2027年增长5.6%。", location="word/document.xml/body/2")
        other = dict(chunk_id="CHo", kind="heading", text="2026年9月迪拜经济简报", location="word/document.xml/body/3")
        second = dict(chunk_id="CHb", kind="paragraph", text="IMF认为迪拜非石油经济放缓。", location="word/document.xml/body/4")
        document = dict(chunks=[heading, first, other, second])
        evidence = [dict(id="E1", chunk_id="CHa", quote=first["text"], quote_start=0, relation_anchors=[], summary="a",
                         original_institution="世界银行"),
                    dict(id="E2", chunk_id="CHb", quote=second["text"], quote_start=0, relation_anchors=[], summary="b",
                         original_institution="IMF")]
        rows = {row["id"]: row for row in passes_mod.inherit_document_context(document, dict(evidence=evidence, reviews=[]))["evidence"]}
        self.assertEqual(rows["E1"]["publication_date"], "2026年10月")
        self.assertIn(dict(chunk_id="CHh", quote=heading["text"], quote_start=0), rows["E1"]["relation_anchors"])
        self.assertTrue(validate.anchored_source_field(rows["E1"], "publication_date"))
        self.assertNotIn("publication_date", rows["E2"])  # the heading does not name IMF

    def test_valueless_copy_of_numeric_claim_is_replaced_with_traceable_review(self):
        chunk = dict(chunk_id="CHa", kind="paragraph", text="迪拜酒店入住率达到180%。", location="word/document.xml/body/3")
        document = dict(chunks=[chunk])
        base = dict(chunk_id="CHa", quote=chunk["text"], quote_start=0, relation_anchors=[], original_institution=None,
                    geography="迪拜", summary="迪拜酒店入住率达到180%")
        evidence = [dict(base, id="E1", value=None),
                    dict(base, id="E2", value="180", value_literal="180%", value_start=chunk["text"].index("180%"))]
        passes = dict(decision="include", candidates=["E1", "E2"], reason="r")
        review = dict(chunk_id="CHa", review_receipt="0" * 64, first_pass=passes, second_pass=passes,
                      final_ids=["E1", "E2"], numeric_dispositions=[], unresolved=[])
        result = passes_mod.inherit_document_context(document, dict(evidence=evidence, reviews=[review]))
        self.assertEqual([row["id"] for row in result["evidence"]], ["E2"])
        row, = result["reviews"]
        self.assertEqual(row["final_ids"], ["E2"])
        rejected, = row["rejected_candidates"]
        self.assertEqual((rejected["id"], rejected["decision"], rejected["replacement_ids"]), ("E1", "replace", ["E2"]))
        self.assertTrue(row["resolution"])
        self.assertEqual(row["review_receipt"], validate.review_record_hash(row, result["evidence"]))
        self.assertEqual(review["final_ids"], ["E1", "E2"])

    def test_clause_and_row_label_periods_and_table_indicators(self):
        text = "2026年第一季度实际GDP增长3.0%，非石油经济增长4.8%。"
        self.assertEqual(passes_mod.clause_period(dict(quote=text, quote_start=0, value_start=text.index("3.0%"))), "2026年第一季度")
        self.assertIsNone(passes_mod.clause_period(dict(quote=text, quote_start=0, value_start=text.index("4.8%"))))
        listed = "1. 迪拜10月通胀率已达5.5%，交通费加速上涨。"
        self.assertEqual(passes_mod.clause_period(dict(quote=listed, quote_start=0, value_start=listed.index("5.5%"))), "10月")
        budget = "内阁批准2027—2029年总额2925亿迪拉姆的预算"
        self.assertEqual(passes_mod.clause_period(dict(quote=budget, quote_start=0, value_start=budget.index("2925"))), "2027—2029年")
        paired = "涨幅由9月的14.7%加快至10月的19.3%。"
        self.assertIsNone(passes_mod.clause_period(dict(quote=paired, quote_start=0, value_start=paired.index("19.3%"))))
        decimal = "1.5%的增速"
        self.assertIsNone(passes_mod.clause_period(dict(quote=decimal, quote_start=0, value_start=0)))
        row = "| 2026年底石油日产量 | 430万桶 | 870万桶 |"
        self.assertEqual(passes_mod.clause_period(dict(quote=row, quote_start=0, value_start=row.index("430"))), "2026年底")
        table = "| 指标 | 阿联酋 | 沙特 |\n| --- | --- | --- |\n" + row
        chunk = dict(chunk_id="CHt", kind="visual_transcription", text=table, location=IMAGE)
        document = dict(source="sources/report.docx", source_hash="sha256:" + "0" * 64, chunks=[chunk])
        raw = dict(raw_atom(chunk, row, "430万桶"), value="430", unit="万桶/日", reference_period="unknown",
                   summary="阿联酋2026年底石油日产量预计为430万桶", information_type="预测/估计数据",
                   information_subtype="预测数据")
        atom, = passes_mod.attach_candidates([raw], document, {"CHt": chunk}, "Report").values()
        self.assertEqual((atom["reference_period"], atom["indicator"]), ("2026年底", "2026年底石油日产量"))

    def test_value_bounds_normalize_ranges_and_fractions(self):
        self.assertEqual(validate.value_bounds("1/3"), dict(value_min=1/3, value_max=1/3))
        self.assertEqual(validate.value_bounds("1.7—1.8"), dict(value_min=1.7, value_max=1.8))
        with self.assertRaisesRegex(ValueError, "zero denominator"):
            validate.value_bounds("3/0")
        text = "完成率为3/0。"
        chunk = dict(chunk_id="CHz", kind="paragraph", text=text, location="word/document.xml/body/1")
        record = dict(chunk_id="CHz", quote=text, quote_start=0, value="3/0", value_literal="3/0", value_start=3)
        validate.host_context(record, chunk, [chunk])
        self.assertNotIn("value_min", record)
        self.assertEqual(validate.value_bounds("90-110"), dict(value_min=90.0, value_max=110.0))
        self.assertEqual(validate.value_bounds("-2.5"), dict(value_min=-2.5, value_max=-2.5))
        self.assertEqual(validate.value_bounds("3,000"), dict(value_min=3000.0, value_max=3000.0))
        text = "海合会通胀率预计降至约1.7%—1.8%。"
        chunk = dict(chunk_id="CHo", kind="paragraph", text=text, location="word/document.xml/body/54")
        document = dict(source="sources/report.docx", source_hash="sha256:" + "0" * 64, chunks=[chunk])
        raw = dict(chunk_id="CHo", quote=text, quote_start=0, summary="海合会通胀率预计降至约1.7%—1.8%",
                   subjects=["通胀率"], information_type="预测/估计数据", information_subtype="预测数据",
                   classification_reason="预测区间", reference_period="2027年", value="1.7—1.8", unit="%",
                   value_literal="1.7%—1.8%", value_start=text.index("1.7%"), qualifier="约", geography="海合会")
        atom, = passes_mod.attach_candidates([raw], document, {"CHo": chunk}, "Report").values()
        self.assertEqual((atom["value_min"], atom["value_max"]), (1.7, 1.8))
        self.assertEqual(validate.atom_issues(document, atom, chunk, {"CHo": chunk}), [])
        self.assertIn("value_min/value_max must equal the bounds of value",
                      validate.atom_issues(document, dict(atom, value_max=2.0), chunk, {"CHo": chunk}))
        self.assertIn("value bounds without numeric value",
                      validate.atom_issues(document, dict(atom, value=None), chunk, {"CHo": chunk}))
        external = validate.host_context({k: v for k, v in raw.items()}, chunk, [chunk])
        self.assertEqual((external["value_min"], external["value_max"]), (1.7, 1.8))

    def test_attribution_is_only_the_citing_section_issuer(self):
        cases = (  # (section heading, original_institution, submitted attribution, expected), from live extractions
            ("ICAEW：出口恢复将支撑2027年中东经济强劲增长", "ICAEW", "地区冲突冲击超过此前预期", None),
            ("ICAEW：出口恢复将支撑2027年中东经济强劲增长", "ICAEW", "美国货币政策", None),
            ("穆迪维持阿联酋“Aa2”主权信用评级，评级展望为稳定：", "穆迪", "油价上涨", None),
            ("穆迪维持阿联酋“Aa2”主权信用评级，评级展望为稳定：", "穆迪", "霍尔木兹海峡贸易运输恢复", None),
            ("惠誉评级：阿联酋经济展望", "惠誉", "惠 Fitch", None),
            ("CaixaBank：海湾经济展望", "CaixaBank", "ADIA, MUBADALA", None),
            ("CaixaBank：海湾经济展望", "CaixaBank", "CaixaBank材料", None),
            ("Emirates NBD：", "Emirates NBD", "Emirates NBD认为", None),
            ("IMF：2026年10月《世界经济展望》", "IMF", "IMF", None),
            ("ISPI：《承压的海湾模式》", "摩根大通", "ISPI", "ISPI"),
            ("Emirates NBD：", "摩根大通", "Emirates NBD认为", "Emirates NBD"),
        )
        text = "报告引用摩根大通预测，预计2026年阿联酋经济收缩4%。"
        body = dict(chunk_id="b", kind="paragraph", text=text, location="word/document.xml/body/2")
        for heading_text, institution, attribution, expected in cases:
            with self.subTest(attribution=attribution, institution=institution):
                heading = dict(chunk_id="h", kind="heading", text=heading_text, location="word/document.xml/body/1")
                atom = dict(chunk_id="b", quote=text, quote_start=0, original_institution=institution,
                            attribution=attribution)
                record = validate.host_context(atom, body, [heading, body])
                self.assertEqual(record.get("attribution"), expected)
                document = dict(chunks=[heading, body])
                issues = validate.atom_issues(document, dict(record, attribution=attribution), body, {"h": heading})
                rejected = "attribution must be the citing report institution named by the section heading"
                self.assertEqual(rejected in issues, attribution != expected)
                if expected:
                    self.assertNotIn(rejected, validate.atom_issues(document, record, body, {"h": heading}))

    def test_application_drops_attribution_removed_by_host(self):
        heading = dict(chunk_id="CHh", kind="heading", text="IMF：2026年10月《世界经济展望》", location="word/document.xml/body/73")
        text = "预计2027年通胀率降至2.5%。"
        body = dict(chunk_id="CHb", kind="paragraph", text=text, location="word/document.xml/body/74")
        document = dict(source="sources/report.docx", source_hash="sha256:" + "0" * 64, chunks=[heading, body])
        visible = {"CHh": heading, "CHb": body}
        raw = dict(chunk_id="CHb", quote=text, quote_start=0, summary="IMF预计2027年阿联酋通胀率降至2.5%",
                   subjects=["通胀率"], information_type="预测/估计数据", information_subtype="预测数据",
                   classification_reason="机构预测", reference_period="2027年", value="2.5", unit="%",
                   value_literal="2.5%", value_start=text.index("2.5%"),
                   original_institution="IMF", publication_date="2026年10月", attribution="IMF")
        atom, = passes_mod.attach_candidates([raw], document, visible, "Report").values()
        self.assertNotIn("attribution", atom)
        self.assertEqual(validate.atom_issues(document, atom, body, visible), [])

    def test_batch_context_and_validator_share_paragraph_source_heading(self):
        imf = dict(chunk_id="H", kind="heading", text="IMF：2026年10月《世界经济展望》", location="word/document.xml/body/1")
        ispi = dict(chunk_id="P", kind="paragraph", text="ISPI：《承压的海湾模式》", location="word/document.xml/body/2")
        between = dict(chunk_id="X", kind="paragraph", text="海湾经济承压。", location="word/document.xml/body/3")
        text = "报告引用摩根大通预测，预计2026年阿联酋经济收缩4%。"
        body = dict(chunk_id="Y", kind="paragraph", text=text, location="word/document.xml/body/4")
        chunks = [imf, ispi, between, body]
        document = dict(source="sources/report.docx", source_hash="sha256:" + "0" * 64, chunks=chunks)
        # The batch starts at Y; only its required context is visible besides Y itself.
        visible = {c["chunk_id"]: c for c in [body, *(chunks[i] for i in batches_mod.required_context(chunks)[3])]}
        self.assertIn("P", visible)
        raw = dict(chunk_id="Y", quote=text, quote_start=0, summary="摩根大通预计2026年阿联酋经济收缩4%",
                   subjects=["经济增长"], information_type="预测/估计数据", information_subtype="预测数据",
                   classification_reason="机构预测", reference_period="2026年", value="4", unit="%",
                   value_literal="4%", value_start=text.index("4%"), original_institution="摩根大通",
                   attribution="ISPI")
        atom, = passes_mod.attach_candidates([raw], document, visible, "Report").values()
        self.assertEqual(atom["attribution"], "ISPI")
        self.assertEqual(validate.atom_issues(document, atom, body, visible), [])

    def test_pdf_year_grid_row_label_names_unknown_indicator(self):
        line = "Non-oil exports growth 3.5 4.1 5.2 4.8"
        grid = dict(chunk_id="CHg", kind="text_block", text=line)
        atom = dict(quote=line, quote_start=0, value="4.1", value_literal="4.1", value_start=line.index("4.1"),
                    indicator="unknown", summary="Non-oil exports growth")
        self.assertEqual(validate.host_context(atom, grid, [grid])["indicator"], "Non-oil exports growth")
        named = dict(atom, indicator="出口增速")
        self.assertEqual(validate.host_context(named, grid, [grid])["indicator"], "出口增速")
        prose = "Exports grew 3.5 percent in 2024."
        text = dict(chunk_id="CHt", kind="text_block", text=prose)
        sentence = dict(atom, quote=prose, value="3.5", value_literal="3.5", value_start=prose.index("3.5"))
        self.assertEqual(validate.host_context(sentence, text, [text])["indicator"], "unknown")

    def test_latin_indicator_and_layout_labels_are_not_issuers(self):
        heading = dict(chunk_id="CHh", kind="heading", text="ICAEW：出口恢复将支撑2027年中东经济强劲增长")
        text = "PMI：8月非石油PMI为55.2"
        indicator = dict(chunk_id="CHp", kind="paragraph", text=text)
        self.assertEqual(validate.heading_provenance(indicator), (None, None))
        self.assertEqual(validate.section_heading([heading, indicator], "CHp"), heading)
        atom = dict(quote=text, quote_start=0, value="55.2", value_literal="55.2", value_start=text.index("55.2"))
        record = validate.host_context(atom, indicator, [indicator])
        self.assertNotIn("report_title", record)
        self.assertIsNone(record.get("original_institution"))
        for label in ("Source: IMF", "Figure 1: 非石油GDP", "Note: 预测值", "Table 2: 财政"):
            self.assertEqual(validate.heading_provenance(dict(kind="heading", text=label)), (None, None))
        report = dict(kind="paragraph", text="IMF：2026年10月《世界经济展望》")
        self.assertEqual(validate.heading_provenance(report), ("IMF", "2026年10月《世界经济展望》"))
        self.assertEqual(validate.heading_provenance(dict(heading)), ("ICAEW", "出口恢复将支撑2027年中东经济强劲增长"))

    def test_submit_rebinds_receipt_after_whole_document_context(self):
        # The heading block is outside the submitter's batch; only the whole document names the report.
        heading = dict(chunk_id="CHh", location="word/document.xml/body/1", kind="paragraph",
                       text="IMF：2026年10月《世界经济展望》")
        text = "预计2027年通胀率降至2.5%。"
        body = dict(chunk_id="CHb", location="word/document.xml/body/2", kind="paragraph", text=text)
        row = dict(id="E1", chunk_id="CHb", quote=text, quote_start=0, value="2.5", unit="%",
                   value_literal="2.5%", value_start=text.index("2.5%"), original_institution="IMF")
        review = dict(chunk_id="CHb", final_ids=["E1"])
        review["review_receipt"] = validate.review_record_hash(review, [row])
        forged = dict(review, review_receipt="0" * 64)
        result = retrieve.host_bundle(dict(evidence=[row], reviews=[review, forged]),
                                          dict(chunks=[heading, body]))
        completed, = result["evidence"]
        self.assertEqual(completed["report_title"], "2026年10月《世界经济展望》")
        self.assertEqual(result["reviews"][0]["review_receipt"], validate.review_record_hash(review, [completed]))
        self.assertEqual(result["reviews"][1], forged)

    def test_wrong_heading_issuer_cannot_overwrite_moody_rating(self):
        old = dict(chunk_id="old", kind="heading", text="ICAEW：2026年10月中东经济展望")
        rating = dict(chunk_id="new", kind="heading", text="穆迪维持阿联酋“Aa2”主权信用评级，评级展望为稳定：")
        atom = dict(quote=rating["text"], quote_start=0, original_institution="ICAEW",
                    publication_date="2026年10月",
                    relation_anchors=[dict(chunk_id="old", quote=old["text"], quote_start=0)])
        record = validate.host_context(atom, rating, [old, rating])
        self.assertEqual(record["original_institution"], "穆迪")
        self.assertIsNone(record["publication_date"])
        self.assertEqual(record["quote"], atom["quote"])

    def test_report_date_requires_valid_calendar_date_and_report_title_is_anchored(self):
        world_bank = dict(chunk_id="wb", kind="heading", text="世界银行-宏观经济与贫困展望：")
        imf = dict(chunk_id="imf", kind="heading", text="IMF：2026年10月《世界经济展望》")
        body = dict(chunk_id="body", kind="paragraph", text="预计阿联酋经济收缩3.9%。")
        atom = dict(quote=body["text"], quote_start=0, publication_date=world_bank["text"],
                    original_institution=None, value="3.9", value_literal="3.9%",
                    value_start=body["text"].index("3.9%"))
        record = validate.host_context(atom, body, [world_bank, body])
        self.assertIsNone(record["publication_date"])
        self.assertEqual(record["report_title"], "宏观经济与贫困展望")
        record = validate.host_context(atom, body, [world_bank, imf, body])
        self.assertEqual((record["publication_date"], record["report_title"]), ("2026年10月", "2026年10月《世界经济展望》"))
        self.assertTrue(validate.anchored_source_field(record, "publication_date"))
        self.assertEqual((record["value"], record["value_literal"]), ("3.9", "3.9%"))
        for wrong in (world_bank["text"], "2026-02-29", "2026年13月"):
            self.assertFalse(validate.valid_publication_date(wrong))
        self.assertTrue(validate.valid_publication_date("2024-02-29"))
        legacy = dict(quote=world_bank["text"], publication_date=world_bank["text"])
        self.assertFalse(validate.anchored_source_field(legacy, "publication_date"))
        self.assertTrue(validate.anchored_source_field(legacy, "publication_date", strict_source_fields=False))

    def test_ispi_reference_to_jpmorgan_keeps_both_institutions(self):
        heading = dict(chunk_id="ispi", kind="heading", text="ISPI：《承压的海湾模式》")
        chunk = dict(chunk_id="growth", kind="paragraph",
                     text="报告引用摩根大通预测，预计2026年阿联酋经济收缩4%。")
        raw = dict(quote=chunk["text"], quote_start=0, original_institution="摩根大通")
        record = validate.host_context(raw, chunk, [heading, chunk])
        self.assertEqual((record["original_institution"], record["attribution"]), ("摩根大通", "ISPI"))
        self.assertEqual(record["relation_anchors"], [dict(chunk_id="ispi", quote=heading["text"], quote_start=0)])

    def test_figure_one_inherits_issuer_and_explicit_caption_takes_precedence(self):
        heading = dict(chunk_id="pdmo", kind="heading", text="Public Debt Management Office：")
        chart = dict(chunk_id="chart", kind="visual_transcription", location=IMAGE, text="| GDP总量 | -2.3% |")
        raw = dict(quote=chart["text"], quote_start=0, original_institution=None,
                   value="-2.3", value_literal="-2.3%", value_start=chart["text"].index("-2.3%"))
        record = validate.host_context(raw, chart, [heading, chart])
        self.assertEqual((record["original_institution"], record["value"]), ("Public Debt Management Office", "-2.3"))
        annotated = dict(chart, text=chart["text"] + "\n数据来源：迪拜数据与统计机构。")
        record = validate.host_context(raw, annotated, [heading, annotated])
        self.assertEqual(record["original_institution"], "迪拜数据与统计机构")
        self.assertTrue(validate.anchored_source_field(record, "original_institution"))
        compiled = dict(chart, text=chart["text"] + "\n资料来源：Wind，作者整理")
        record = validate.host_context(raw, compiled, [heading, compiled])
        self.assertEqual(record["original_institution"], "Public Debt Management Office")

    def test_filling_issuer_keeps_date_printed_in_the_quote(self):
        heading = dict(chunk_id="h", kind="heading", text="穆迪维持阿联酋“Aa2”主权信用评级，评级展望为稳定：")
        text = "穆迪2026年10月发布的报告预计2027年阿联酋经济增长4.5%。"
        body = dict(chunk_id="b", kind="paragraph", text=text)
        atom = dict(quote=text, quote_start=0, original_institution=None, publication_date="2026年10月")
        record = validate.host_context(atom, body, [heading, body])
        self.assertEqual((record["original_institution"], record["publication_date"]), ("穆迪", "2026年10月"))

    def test_figure_three_year_end_daily_oil_production_is_a_forecast(self):
        heading = dict(chunk_id="nbd", kind="heading", text="Emirates NBD:")
        text = "阿联酋日产量由2026年5月的210万桶回升至6月的380万桶，预计年底达到430万桶。"
        body = dict(chunk_id="body", kind="paragraph", text=text)
        row = "| 2026年底石油日产量 | 430万桶 | 870万桶 |"
        chart = dict(chunk_id="chart", kind="visual_transcription", location=IMAGE,
                     text="| 指标 | 阿联酋 | 沙特 |\n| --- | --- | --- |\n" + row)
        atom = dict(quote=row, quote_start=chart["text"].index(row), value="870", value_literal="870万桶",
                    value_start=chart["text"].index("870万桶"), unit="万桶", information_type="事实数据")
        record = validate.host_context(atom, chart, [heading, chart, body])
        self.assertEqual((record["value"], record["unit"], record["information_subtype"]), ("870", "万桶", "预测数据"))
        self.assertIn(dict(chunk_id="body", quote=text, quote_start=0), record["relation_anchors"])
        errors = []
        validate.check_numeric(record, chart["text"], atom["quote_start"], len(chart["text"]),
                               errors.append, chart["kind"])
        self.assertEqual(errors, [])

    def test_comparison_of_forecasts_is_a_qualitative_judgment(self):
        text = "IMF对阿联酋2026年经济增长的判断较同期世界银行预测悲观，对2027年经济复苏的判断也更为谨慎。"
        chunk = dict(chunk_id="comparison", kind="paragraph", text=text)
        record = validate.host_context(dict(quote=text, quote_start=0, value=None,
                                            information_type="预测/估计数据"), chunk, [chunk])
        self.assertEqual((record["information_type"], record["information_subtype"]), ("观点判断", "评价判断"))

    def test_duplicate_numeric_occurrence_preserves_review_and_distinct_values(self):
        from research_core import information

        first = dict(id="E1", chunk_id="C", quote="基准利率从3.65%提高到3.9%", quote_start=0,
                     value="3.65", value_start=5, summary="基准利率从3.65%提高到3.9%")
        duplicate = dict(first, id="E2", summary="调整前基准利率为3.65%")
        second = dict(first, id="E3", value="3.9", value_start=13)
        evidence = [first, duplicate, second]
        review = dict(chunk_id="C", final_ids=["E1", "E2", "E3"])
        review["review_receipt"] = validate.review_record_hash(review, evidence)
        result = information.collapse_numeric_copies(dict(evidence=evidence, reviews=[review]))
        self.assertEqual([r["id"] for r in result["evidence"]], ["E2", "E3"])
        row, = result["reviews"]
        self.assertEqual(row["rejected_candidates"][0]["replacement_ids"], ["E2"])
        self.assertEqual(row["review_receipt"], validate.review_record_hash(row, result["evidence"]))

    def test_report_links_matching_chart_and_prose_occurrences(self):
        from research_core.report import parallel_occurrences

        row = dict(source="sources/uae.docx", original_institution="Emirates NBD", geography="阿联酋",
                   indicator="石油GDP增速", reference_period="2027年", value="25.1", unit="%",
                   information_type="预测/估计数据", information_subtype="预测数据")
        chart = dict(row, id="chart", chunk_id="c")
        prose = dict(row, id="prose", chunk_id="p")
        chunks = {"c": {"kind": "visual_transcription"}, "p": {"kind": "paragraph"}}
        self.assertEqual(parallel_occurrences([chart, prose], chunks), {"chart": "prose", "prose": "chart"})
        self.assertEqual(parallel_occurrences([chart, dict(prose, geography="沙特")], chunks), {})
        labelled = dict(chart, reference_period="2027e", value_direction="level")
        approximate = dict(prose, qualifier="约")
        self.assertEqual(parallel_occurrences([labelled, approximate], chunks), {"chart": "prose", "prose": "chart"})
        self.assertEqual(parallel_occurrences([labelled, dict(prose, qualifier="超过")], chunks), {})
        self.assertEqual(parallel_occurrences([chart, dict(prose, value_direction="down")], chunks), {})

    def test_numeric_context_anchors_reference_period_for_p15_and_p32(self):
        for text, literal, expected in (
            ("9月17日美联储加息25基点后，阿联酋在17日将基准利率从3.65%提高到3.9%。", "3.9%", "9月17日"),
            ("尽管2026年财政支出预计增加近20%，政府合并财政盈余仍将达到GDP的4%，政府合并债务率仅为22.8%，远低于中位数。", "22.8%", "2026年"),
        ):
            with self.subTest(literal=literal):
                chunk = dict(chunk_id="P", kind="paragraph", text=text)
                record = validate.host_context(dict(quote=text, quote_start=0, value=literal[:-1],
                                                    value_start=text.index(literal), value_literal=literal,
                                                    reference_period="unknown"), chunk, [chunk])
                self.assertEqual(record["reference_period"], expected)
        disconnected = "9月17日美联储加息25基点后，阿联酋在17日将基准利率提高到3.9%。此后通胀率持平于3.2%。"
        self.assertIsNone(validate.numeric_reference_period(
            dict(quote=disconnected, quote_start=0, value_start=disconnected.index("3.2%"))))

    def test_macro_chart_uses_single_country_from_adjacent_text(self):
        title = dict(chunk_id="title", kind="heading", text="世界银行-宏观经济与贫困展望：")
        body = dict(chunk_id="body", kind="paragraph", text="世界银行预计，阿联酋经济收缩1.6%。")
        text = "宏观经济历史数据及预测（单位：%）\n\n| 指标 | 2026e |\n| --- | --- |\n| 实际GDP | -1.6 |"
        chart = dict(chunk_id="chart", kind="visual_transcription", location=IMAGE, text=text)
        row = "| 实际GDP | -1.6 |"
        atom = dict(quote=row, quote_start=text.index(row), value="-1.6", value_literal="-1.6",
                    value_start=text.index("-1.6"), geography="unknown", indicator="unknown")
        result = validate.host_context(atom, chart, [title, body, chart])
        self.assertEqual((result["geography"], result["indicator"], result["reference_period"]),
                         ("阿联酋", "实际GDP", "2026e"))
        self.assertIn(dict(chunk_id="body", quote="阿联酋", quote_start=body["text"].index("阿联酋")),
                      result["relation_anchors"])
        ambiguous = dict(body, text=body["text"] + "沙特也出现经济收缩。")
        result = validate.host_context(atom, chart, [title, ambiguous, chart])
        self.assertEqual(result["geography"], "unknown")

    def test_report_filters_by_institution_without_embedding_records(self):
        from research_core.report import figure, search_text

        row = dict(summary="IMF预计2027年通胀率降至2.5%", quote="预计2027年通胀率降至2.5%。", indicator="通胀率",
                   geography="阿联酋", reference_period="2027年", value="2.5", unit="%", qualifier=None,
                   original_institution="IMF", subjects=["通胀率"], source_hash="sha256:secret")
        text = search_text(row)
        self.assertIn("IMF", text)
        self.assertIn("2027年", text)
        self.assertNotIn("sha256", text)
        self.assertEqual(figure(row), "2.5% 2027年")
        self.assertEqual(figure(dict(row, value=None)), "")


if __name__ == "__main__":
    unittest.main()
