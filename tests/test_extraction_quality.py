"""Extraction data quality: section context, table headers, provenance, duplicates and numeric bounds."""
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from research_core import common, information, retrieve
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


class ExtractionQuality(unittest.TestCase):
    def test_compound_units_are_tokenized_whole(self):
        cases = (
            ("Super 98 从 4.40 迪拉姆/升降至 4.15 迪拉姆/升，", ["4.40 迪拉姆/升", "4.15 迪拉姆/升"]),
            ("油价每桶约91美元/桶。", ["91美元/桶"]),
            ("电价0.38元/千瓦时，日产380万桶／日。", ["0.38元/千瓦时", "380万桶／日"]),
            ("占比5%/年，另有3亿美元/项目以外的支出。", ["5%/年", "3亿美元"]),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                spans = validate.numeric_spans(dict(text=text, kind="paragraph"))
                self.assertEqual([token for _start, _end, token in spans], expected)

    def test_compound_unit_number_passes_extraction_with_its_printed_unit(self):
        text = "Super 98 汽油价格降至 4.15 迪拉姆/升。"
        document = ingest.parse_document(text.encode("utf-8"), "sources/price.txt")
        chunk, = document["chunks"]
        (start, _end, token), = [span for span in validate.numeric_spans(chunk) if "迪拉姆" in span[2]]
        payload = dict(chunks=[chunk], adjacent=[], human_feedback=[], validation_feedback={}, first=[],
                       numeric_tokens={"1": dict(chunk_id=chunk["chunk_id"], start=start, token=token)})
        level = next(key for key, subtype in contracts.COMPACT_SUBTYPES.items() if subtype == "水平数据")
        # Live shape: the model writes only the numerator while the source prints a compound unit.
        atom = dict(source_id="n1", claim="Super 98 汽油价格降至 4.15 迪拉姆/升", subjects=["Super 98 汽油"],
                    why="价格水平", relation_anchors=[], details=[{"field": "unit", "value": "迪拉姆"}],
                    **{"class": level})
        response = {"reviews": {"1": dict(reason="Checked", edits=[dict(op="add", atom=atom)])}}
        with patch.object(protocol.host, "model", return_value=response):
            result = protocol.compact_atom_call(contracts.REVIEW_PROMPT, payload, api_key="test-key",
                                                model_name="deepseek-flash", reasoning_effort="none",
                                                provider="deepseek")
        self.assertEqual(result["review_errors"], {})
        completed, = result["reviews"][chunk["chunk_id"]]["add"]
        self.assertEqual((completed["value"], completed["unit"]), ("4.15", "迪拉姆/升"))
        checked, = passes_mod.attach_candidates([completed], document, {chunk["chunk_id"]: chunk}, "价格").values()
        self.assertEqual((checked["unit"], checked["value_literal"]), ("迪拉姆/升", "4.15 迪拉姆/升"))

    def test_magnitude_and_counted_word_are_one_printed_unit(self):
        cases = (
            ("远期规划吞吐能力 1500 万标准箱（TEU）。", ["1500 万标准箱"]),
            ("货物总吞吐量突破 1.1 亿吨，人均GDP 为5.1万美元。", ["1.1 亿吨", "5.1万美元"]),
            ("投资1.2万亿美元，接待2800万人次，发电3亿千瓦时。", ["1.2万亿美元", "2800万人次", "3亿千瓦时"]),
            ("融资50亿人民币和30亿欧元，日产2万桶/日，建设4亿平方米。", ["50亿人民币", "30亿欧元", "2万桶/日", "4亿平方米"]),
            ("新增5万个岗位、7万辆汽车、9亿度电。", ["5万", "7万", "9亿"]),
            # The next word starts with a counted word; the magnitude stays alone.
            ("由3万升至5万台阶，另有2万个体户和4万家电企业。", ["3万", "5万", "2万", "4万"]),
            ("人口约1024 万，人均收入8万人均水平。", ["1024 万", "8万"]),
            # In a denominator the magnitude always counts something, so its counted word belongs to the unit.
            ("商业密度12家/万人，发案3次/万人。", ["12家/万人", "3次/万人"]),
            ("每股分红折合5元/万股，费用2美元/万户。", ["5元/万股", "2美元/万户"]),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                spans = validate.numeric_spans(dict(text=text, kind="paragraph"))
                self.assertEqual([token for _start, _end, token in spans], expected)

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
                response = {"reviews": {"1": dict(reason="Checked", edits=[dict(op="add", atom=atom)])}}
                with patch.object(protocol.host, "model", return_value=response):
                    result = protocol.compact_atom_call(contracts.REVIEW_PROMPT, payload, api_key="test-key",
                                                        model_name="deepseek-flash", reasoning_effort="none",
                                                        provider="deepseek")
                completed, = result["reviews"][chunk["chunk_id"]]["add"]
                checked, = passes_mod.attach_candidates([completed], document, {chunk["chunk_id"]: chunk},
                                                        "港口").values()
                self.assertEqual((checked["value"], checked["unit"], checked["value_literal"]),
                                 (value, unit, literal))

    def test_counted_character_after_a_magnitude_is_read_by_the_model_not_the_program(self):
        level = next(key for key, subtype in contracts.COMPACT_SUBTYPES.items() if subtype == "水平数据")

        def extract(text, unit):
            document = ingest.parse_document(text.encode("utf-8"), "sources/firm.txt")
            chunk, = document["chunks"]
            start, _end, token = validate.numeric_spans(chunk)[-1]
            payload = dict(chunks=[chunk], adjacent=[], human_feedback=[], validation_feedback={}, first=[],
                           numeric_tokens={"1": dict(chunk_id=chunk["chunk_id"], start=start, token=token)})
            atom = dict(source_id="n1", claim=text, subjects=["指标"], why="水平", relation_anchors=[],
                        details=[{"field": "unit", "value": unit}], **{"class": level})
            response = {"reviews": {"1": dict(reason="Checked", edits=[dict(op="add", atom=atom)])}}
            with patch.object(protocol.host, "model", return_value=response):
                result = protocol.compact_atom_call(contracts.REVIEW_PROMPT, payload, api_key="test-key",
                                                    model_name="deepseek-flash", reasoning_effort="none",
                                                    provider="deepseek")
            completed, = result["reviews"][chunk["chunk_id"]]["add"]
            checked, = passes_mod.attach_candidates([completed], document, {chunk["chunk_id"]: chunk},
                                                    "企业").values()
            issues = validate.atom_issues(document, checked, chunk, {chunk["chunk_id"]: chunk})
            return (checked["unit"], checked["value_literal"]), [issue for issue in issues if "unit" in issue]

        # The next word starts with a counted character: the model's magnitude stays.
        for text, unit, literal in (("公司完成超2亿股权融资。", "亿", "2亿"), ("公司服务超3万股东。", "万", "3万"),
                                    ("大会接待2万台商。", "万", "2万"), ("累计引进5亿台资。", "亿", "5亿"),
                                    ("项目投入2亿人工智能研发。", "亿", "2亿"),
                                    ("当地投入3亿升级改造。", "亿", "3亿")):
            with self.subTest(text=text):
                self.assertEqual(extract(text, unit), ((unit, literal), []))
        # A real counted character is kept when the model reads it and the source prints it right there.
        for text, unit, literal in (("全年销售7万辆汽车。", "万辆", "7万"), ("改造惠及3万户居民。", "万户", "3万")):
            with self.subTest(text=text):
                self.assertEqual(extract(text, unit), ((unit, literal), []))
        self.assertIn(validate.UNIT_CONTEXT_ERROR, extract("全年销售7万辆汽车。", "万户")[1])
        # A compound unit keeps its whole denominator, even when the model copies a truncated one.
        for unit in ("家/万人", "家/万"):
            with self.subTest(unit=unit):
                self.assertEqual(extract("当地商业密度为12家/万人。", unit), (("家/万人", "12家/万人"), []))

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

    def test_compact_pdf_review_includes_unit_source_outside_the_batch(self):
        note, header, row = [
            dict(chunk_id=f"CH{i:024x}", location=location, kind=kind, text=text, page=1)
            for i, (location, kind, text) in enumerate((
                ("page 1/block 1", "text_block", "Units: %"),
                ("page 1/table 1/row 1", "csv_row", "Month,Growth"),
                ("page 1/table 1/row 2", "csv_row", "May,7.1"),
            ))
        ]
        doc = dict(source="sources/grid.pdf", source_hash="sha256:" + "a" * 64,
                   backend="pdf-local", parse_status="parsed", chunks=[note, header, row])
        cid = row["chunk_id"]
        raw = raw_atom(row, row["text"], "7.1", unit="unknown", summary="五月增长率为7.1%",
                       reference_period="May")
        atom, = passes_mod.attach_candidates([raw], doc, {cid: row}, "表格").values()
        self.assertEqual(atom["unit"], "%")
        self.assertEqual(atom["relation_anchors"][0]["chunk_id"], note["chunk_id"])

        def generate(prompt, payload, **options):
            return protocol.compact_atom_call(prompt, payload, model_name="gpt-6-luna",
                                              reasoning_effort="low", **options)

        generate.execution_identity = [contracts.COMPACT_ATOM_PROTOCOL]

        def respond(_prompt, request, **_options):
            self.assertEqual(set(request["target"]), {"1"})
            self.assertIn("Units: %", request["context"]["c1"]["excerpts"].values())
            self.assertEqual(request["first"][0]["relation_anchors"], [{"chunk_id": "c1", "quote": "%"}])
            return {"reviews": {"1": {"reason": "原表及单位核对通过", "edits": []}}}

        bundle = dict(atom_version=validate.ATOM_VERSION, parse_checksum="fixture",
                      retrieval_version=retrieve.RETRIEVE_VERSION, review_method="same_context",
                      review_provenance=dict(origin="离线测试", protocol="direct-review"), evidence=[], reviews=[])
        for candidate in (atom, dict(atom, unit="unknown", relation_anchors=[])):
            with self.subTest(saved=candidate is not atom), patch.object(protocol.chatgpt, "generate", side_effect=respond):
                accepted = passes_mod.review_atoms(doc, [row], [], {atom["id"]: candidate}, {cid: "原表"},
                    bundle, [], generate, report_label="表格", show_stage=lambda *_args, **_kwargs: None)
                self.assertEqual(accepted[cid]["evidence"][0]["unit"], "%")

    def test_legacy_unknown_unit_in_a_declared_pdf_table_stays_valid(self):
        note, header, row = [
            dict(chunk_id=f"CH{i:024x}", location=location, kind=kind, text=text, page=1)
            for i, (location, kind, text) in enumerate((
                ("page 1/block 1", "text_block", "Units: %"),
                ("page 1/table 1/row 1", "csv_row", "Month,Growth"),
                ("page 1/table 1/row 2", "csv_row", "May,7.1"),
            ))
        ]
        doc = dict(source="sources/grid.pdf", source_hash="sha256:" + "a" * 64,
                   backend="pdf-local", parse_status="parsed", chunks=[note, header, row])
        blocks = {chunk["chunk_id"]: chunk for chunk in doc["chunks"]}
        raw = raw_atom(row, row["text"], "7.1", unit="unknown", summary="五月增长率为7.1%", reference_period="May")
        atom, = passes_mod.attach_candidates([raw], doc, blocks, "表格").values()
        source = dict(chunk_id=note["chunk_id"], quote="%", quote_start=note["text"].index("%"))
        for anchors in ([], [source]):
            legacy = dict(atom, unit="unknown", relation_anchors=anchors)
            legacy["id"] = validate.evidence_id(legacy)
            self.assertEqual(validate.atom_issues(doc, legacy, row, blocks), [])
        wrong = dict(atom, unit="美元", relation_anchors=[source])
        wrong["id"] = validate.evidence_id(wrong)
        self.assertIn(validate.UNIT_CONTEXT_ERROR, validate.atom_issues(doc, wrong, row, blocks))

    def test_english_printed_unit_still_rejects_translation_and_error_names_the_printed_unit(self):
        text = "GDP reached 1.9 trillion dirhams in 2025."
        doc = ingest.parse_document(f"<p>{text}</p>".encode(), "sources/gdp.html")
        chunk, = doc["chunks"]
        blocks = {chunk["chunk_id"]: chunk}
        copied = raw_atom(chunk, text, "1.9 trillion dirhams", value="1.9", unit="trillion dirhams",
                          summary="GDP reached 1.9 trillion dirhams", reference_period="2025")
        atom, = passes_mod.attach_candidates([copied], doc, blocks, "HTML").values()
        self.assertEqual(validate.atom_issues(doc, atom, chunk, blocks), [])
        translated = dict(atom, unit="万亿迪拉姆")
        translated["id"] = validate.evidence_id(translated)
        issues = validate.atom_issues(doc, translated, chunk, blocks)
        self.assertIn(validate.UNIT_CONTEXT_ERROR, issues)
        self.assertTrue(any("trillion dirhams" in issue and "verbatim" in issue for issue in issues), issues)

    def test_extraction_prompt_requires_printed_unit_without_teaching_normalization(self):
        fields = contracts.COMPACT_ATOM_FIELDS
        self.assertIn("exactly as printed", fields)
        self.assertIn("never translate, normalize or convert", fields)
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

    def test_review_request_carries_the_table_unit_text_when_the_first_unit_conflicts(self):
        note, header, row = [
            dict(chunk_id=f"CH{i:024x}", location=location, kind=kind, text=text, page=1)
            for i, (location, kind, text) in enumerate((
                ("page 1/block 1", "text_block", "Units: %"),
                ("page 1/table 1/row 1", "csv_row", "Month,Growth"),
                ("page 1/table 1/row 2", "csv_row", "May,7.1"),
            ))
        ]
        doc = dict(source="sources/grid.pdf", source_hash="sha256:" + "a" * 64,
                   backend="pdf-local", parse_status="parsed", chunks=[note, header, row])
        cid = row["chunk_id"]
        raw = raw_atom(row, row["text"], "7.1", unit="美元", summary="五月增长率为7.1美元", reference_period="May")
        atom, = passes_mod.attach_candidates([raw], doc, {cid: row}, "表格").values()
        self.assertEqual(atom["unit"], "美元")
        self.assertIn(note["chunk_id"], [a["chunk_id"] for a in atom["relation_anchors"]])

        def generate(prompt, payload, **options):
            return protocol.compact_atom_call(prompt, payload, model_name="gpt-6-luna",
                                              reasoning_effort="low", **options)

        generate.execution_identity = [contracts.COMPACT_ATOM_PROTOCOL]
        seen = []

        def respond(_prompt, request, **_options):
            seen.append(request)
            return {"reviews": {"1": {"reason": "单位与表注冲突，已核对", "edits": []}}}

        bundle = dict(atom_version=validate.ATOM_VERSION, parse_checksum="fixture",
                      retrieval_version=retrieve.RETRIEVE_VERSION, review_method="same_context",
                      review_provenance=dict(origin="离线测试", protocol="direct-review"), evidence=[], reviews=[])
        with patch.object(protocol.chatgpt, "generate", side_effect=respond):
            try:
                passes_mod.review_atoms(doc, [row], [], {atom["id"]: atom}, {cid: "原表"},
                    bundle, [], generate, report_label="表格", show_stage=lambda *_args, **_kwargs: None)
            except Exception:
                pass
        request = seen[0]
        self.assertIn("Units: %", request["context"]["c1"]["excerpts"].values())
        self.assertEqual(request["first"][0]["relation_anchors"][-1], {"chunk_id": "c1", "quote": "%"})

    def test_percent_with_denominator_note_keeps_its_exact_percent_anchor(self):
        note, header, row = [
            dict(chunk_id=f"CH{i:024x}", location=location, kind=kind, text=text, page=1)
            for i, (location, kind, text) in enumerate((
                ("page 1/block 1", "text_block", "Units: % of GDP"),
                ("page 1/table 1/row 1", "csv_row", "Year,Public debt"),
                ("page 1/table 1/row 2", "csv_row", "2025,71.2"),
            ))
        ]
        doc = dict(source="sources/grid.pdf", source_hash="sha256:" + "a" * 64,
                   backend="pdf-local", parse_status="parsed", chunks=[note, header, row])
        blocks = {chunk["chunk_id"]: chunk for chunk in doc["chunks"]}
        source = dict(chunk_id=note["chunk_id"], quote="%", quote_start=note["text"].index("%"))
        raw = raw_atom(row, row["text"], "71.2", unit="unknown", summary="2025年公共债务为71.2%",
                       reference_period="2025")
        atom, = passes_mod.attach_candidates([raw], doc, blocks, "表格").values()
        self.assertEqual(atom["unit"], "%")
        self.assertIn(source, atom["relation_anchors"])
        self.assertEqual(validate.atom_issues(doc, atom, row, blocks), [])
        legacy = dict(atom, relation_anchors=[source])
        legacy["id"] = validate.evidence_id(legacy)
        self.assertEqual(validate.atom_issues(doc, legacy, row, blocks), [])

    def test_grid_pdf_units_are_scoped_to_the_adjacent_table_and_keep_legacy_cache(self):
        import pymupdf

        with TemporaryDirectory() as temp, pymupdf.open() as pdf:
            project = Path(temp)
            (project / "sources").mkdir()
            page = pdf.new_page()
            page.insert_text((60, 53), "Units: %")
            for y, value in ((60, "7.1"), (160, "100")):
                for x in (60, 150, 240):
                    page.draw_line((x, y), (x, y+40))
                for edge in (y, y+20, y+40):
                    page.draw_line((60, edge), (240, edge))
                for x, row_y, content in ((64, y+14, "Month"), (154, y+14, "Value"),
                                          (64, y+34, "May"), (154, y+34, value)):
                    page.insert_text((x, row_y), content)
            (project / "sources" / "grid.pdf").write_bytes(pdf.tobytes())
            job, = retrieve.plan(project, "initial")["jobs"]
            doc = retrieve.read_parse(project / "library", job)
            self.assertEqual(doc["parse_status"], "parsed", doc["issues"])
            note, first_header, first, second_header, second = doc["chunks"]
            self.assertEqual([first["kind"], second["kind"]], ["csv_row", "csv_row"])
            blocks = {chunk["chunk_id"]: chunk for chunk in doc["chunks"]}
            source = dict(chunk_id=note["chunk_id"], quote="%", quote_start=note["text"].index("%"))
            atoms = []
            for chunk, literal, unit in ((first, "7.1", "%"), (second, "100", "unknown")):
                raw = raw_atom(chunk, chunk["text"], literal, unit="unknown", reference_period="May",
                               summary=f"五月结果为{literal}")
                atom, = passes_mod.attach_candidates([raw], doc, blocks, "表格").values()
                self.assertEqual(atom["unit"], unit)
                self.assertEqual(validate.atom_issues(doc, atom, chunk, blocks), [])
                if chunk is first:
                    self.assertIn(source, atom["relation_anchors"])
                    legacy = dict(atom, summary="五月结果为7.1%", relation_anchors=[source])
                    legacy["id"] = validate.evidence_id(legacy)
                    atom = legacy
                else:
                    self.assertIn(validate.UNIT_CONTEXT_ERROR, validate.atom_issues(
                        doc, dict(atom, unit="%", relation_anchors=[source]), chunk, blocks))
                atoms.append(atom)
            reviews = [review_record(chunk, [atom for atom in atoms if atom["chunk_id"] == chunk["chunk_id"]])
                       for chunk in (note, first_header, first, second_header, second)]
            bundle = information.identify(dict(atom_version=validate.ATOM_VERSION,
                parse_checksum=job["parse_checksum"], retrieval_version=retrieve.RETRIEVE_VERSION,
                review_method="same_context", review_provenance=dict(origin="已验收 PDF"),
                evidence=atoms, reviews=reviews))
            cache = retrieve.evidence_path(project / "library", job)
            common.save_record(cache, bundle)
            before = cache.read_bytes()
            plan = retrieve.plan(project, "cached")
            self.assertEqual(plan["jobs"][0]["action"], "reuse")
            self.assertEqual(plan["metrics"]["quarantined"], 0)
            self.assertEqual(cache.read_bytes(), before)
            # A table-wide unit applies to the first data column, but not to its year heading.
            years = dict(first_header, text="2025,2026")
            values = dict(first, text="7.1,8.3")
            index = validate.TableUnitIndex([note, years, values])
            self.assertIsNone(index.unit(years, 0, 4, [source]))
            self.assertEqual(index.unit(values, 0, 3, [source]), ("%", source))
            periods = dict(first_header, text="Year,Growth")
            yearly = dict(first, text="2025,7.1")
            index = validate.TableUnitIndex([note, periods, yearly])
            self.assertIsNone(index.unit(yearly, 0, 4, [source]))
            self.assertEqual(index.unit(yearly, 5, 8, [source]), ("%", source))
            old_note = {k: v for k, v in note.items() if k not in ("bbox", "page")}
            index = validate.TableUnitIndex([old_note, periods, yearly])
            self.assertEqual(index.unit(yearly, 5, 8, [source]), ("%", source))
            other_page = dict(old_note, location="page 2/block 1")
            index = validate.TableUnitIndex([other_page, periods, yearly])
            self.assertIsNone(index.unit(yearly, 5, 8, [source]))

    def test_saved_html_table_accepts_separately_quoted_unit(self):
        document = ingest.parse_document(
            b"<p>Units: %</p><table><tr><th>Year</th><th>Growth</th></tr>"
            b"<tr><td>2025</td><td>7.1</td></tr></table>", "sources/table.html")
        declaration, _, row = document["chunks"]
        blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
        raw = raw_atom(row, row["text"], "7.1", unit="%", relation_anchors=[
            dict(chunk_id=declaration["chunk_id"], quote="%", quote_start=declaration["text"].index("%"))])
        atom, = passes_mod.attach_candidates([raw], document, blocks, "HTML 表格").values()
        self.assertEqual(validate.atom_issues(document, atom, row, blocks), [])
        self.assertIn(validate.UNIT_CONTEXT_ERROR,
                      validate.atom_issues(document, dict(atom, relation_anchors=[]), row, blocks))

    def test_pdf_table_percentages_use_the_separate_unit_line_and_keep_signed_cells(self):
        import pymupdf

        fixture = json.loads((Path(__file__).parent / "fixtures/batch-k-chart-periods.json").read_text(encoding="utf-8"))
        units = "Source: engineering fixture, translated excerpt. Values are percentages."
        # Market GDP's 2025/2026e/2027f observations are printed in the first chart block.
        market = fixture["chunks"][0]["text"].splitlines()[-2].strip("|").split("|")[-4:-1]
        emissions = fixture["chunks"][1]["text"].splitlines()[-1].strip("|").split("|")[-4:-1]
        rows = ["Real GDP growth (market prices) " + " ".join(v.strip() for v in market),
                "Greenhouse gas emissions growth " + " ".join(v.strip() for v in emissions)]
        with TemporaryDirectory() as tmp, pymupdf.open() as pdf:
            page = pdf.new_page()
            for index, line in enumerate([units, "Indicator 2025 2026e 2027f", *rows, "Forecast spread 1.2 - 3.4 5.6 7.8"]):
                page.insert_text((50, 50 + 36 * index), line)
            project = Path(tmp)
            (project / "sources").mkdir()
            pdf.save(project / "sources" / "table.pdf")
            job, = retrieve.plan(project, "pdf-fixture")["jobs"]
            document = retrieve.read_parse(project / "library", job)
            blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}

            def issues(chunk, literal, *, context=None, unit="%"):
                visible = blocks if context is None else context
                raw = raw_atom(chunk, chunk["text"], literal, unit=unit)
                atom, = passes_mod.attach_candidates(
                    [raw], dict(document, chunks=list(visible.values())), visible, "table.pdf").values()
                return validate.atom_issues(document, atom, chunk, visible), atom

            declaration, _, *data = blocks.values()
            for chunk, literals in zip(data, (market, emissions)):
                for literal in map(str.strip, literals):
                    with self.subTest(literal=literal, row=chunk["text"]):
                        problems, atom = issues(chunk, literal)
                        self.assertEqual(problems, [])
                        self.assertTrue(any(a["chunk_id"] == declaration["chunk_id"] for a in atom["relation_anchors"]))
            chunk = data[0]
            without_unit = {key: row for key, row in blocks.items() if row is not declaration}
            self.assertIn("unit not supported by literal/quoted unit context",
                          issues(chunk, market[0].strip(), context=without_unit)[0])
            self.assertIn("unit not supported by literal/quoted unit context",
                          issues(chunk, market[0].strip(), unit="美元")[0])
            other_page = blocks | {declaration["chunk_id"]: dict(declaration, page=2)}
            self.assertIn("unit not supported by literal/quoted unit context",
                          issues(chunk, market[0].strip(), context=other_page)[0])
            points = blocks | {declaration["chunk_id"]: dict(declaration, text="Values are percentage points.")}
            self.assertIn("unit not supported by literal/quoted unit context",
                          issues(chunk, market[0].strip(), context=points)[0])
            self.assertIn("partial numeric range", issues(data[-1], "1.2")[0])
            self.assertEqual(issues(data[-1], "1.2 - 3.4")[0], [])

    def test_pdf_table_unit_with_plain_year_header(self):
        text = "Values are percentages.\nIndicator 2021 2022 2023\nReal GDP growth 1.5 2.5 3.5\nInflation 2.0 2.1 2.2"
        chunk = dict(chunk_id="CH1", kind="text_block", page=1, text=text)
        start = text.index("1.5")
        unit = validate.pdf_table_unit(chunk, start, start + 3, [chunk])
        self.assertEqual(unit["quote"], "Values are percentages")
        start = text.index("2.1")
        self.assertIsNotNone(validate.pdf_table_unit(chunk, start, start + 3, [chunk]))
        bare = dict(chunk, text=text.split("\n", 1)[1])
        start = bare["text"].index("1.5")
        self.assertIsNone(validate.pdf_table_unit(bare, start, start + 3, [bare]))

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

    def test_numbers_in_headed_table_data_cells_cannot_be_disposed(self):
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
        heading = dict(chunk_id="CHh", kind="paragraph", text="IMF：2026年10月《世界经济展望》")
        text = "预计2027年通胀率降至2.5%。"
        body = dict(chunk_id="CHb", kind="paragraph", text=text)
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
        self.assertEqual((record["value"], record["value_literal"], record["value_direction"]), ("3.9", "3.9%", "down"))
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
        self.assertEqual((record["original_institution"], record["value"], record["value_direction"]),
                         ("Public Debt Management Office", "-2.3", "down"))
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
        self.assertEqual((record["value"], record["unit"], record["information_subtype"]), ("870", "万桶/日", "预测数据"))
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
        self.assertEqual(result["value_direction"], "down")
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
