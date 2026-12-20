"""XLSX tables: displayed cell text, column-header units, and the xlsx-local-3 contract."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule, ColorScaleRule, FormulaRule
from openpyxl.styles import Color, Font
from openpyxl.styles.differential import DifferentialStyle
from openpyxl.formatting.rule import Rule
from openpyxl.styles.numbers import NumberFormat

from research_core import common, information, ingest, local_sources, retrieve, validate
from research_app.stages.extraction import passes as passes_mod
from test_extraction_quality import raw_atom, review_record

PERCENT, NEGATIVE_PERCENT = "0.0%", "0.0%;(0.0%)"
ACCOUNTING = '_(* #,##0_);_(* (#,##0);_(* "-"_);_(@_)'


def workbook(*sheets):
    """Each sheet is (title, [[(value, number_format or None), ...], ...]); a None row is a blank row."""
    book = Workbook()
    book.remove(book.active)
    for title, rows in sheets:
        sheet = book.create_sheet(title)
        for r, row in enumerate(rows, 1):
            for c, cell in enumerate(row or (), 1):
                value, fmt = cell if isinstance(cell, tuple) else (cell, None)
                sheet.cell(r, c, value)
                if fmt:
                    sheet.cell(r, c).number_format = fmt
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def parse(*sheets, name="sources/table.xlsx", rules=()):
    """rules: (sheet title, range, openpyxl rule) applied before saving."""
    if not rules:
        return ingest.parse_document(workbook(*sheets), name)
    from openpyxl import load_workbook
    book = load_workbook(BytesIO(workbook(*sheets)))
    for title, area, rule in rules:
        book[title].conditional_formatting.add(area, rule)
    stream = BytesIO()
    book.save(stream)
    return ingest.parse_document(stream.getvalue(), name)


def number_format_rule(fmt, formula="TRUE"):
    return Rule(type="expression", formula=[formula], dxf=DifferentialStyle(numFmt=NumberFormat(numFmtId=164, formatCode=fmt)))


def unit_index(document):
    return validate.document_unit_index(document)


def unit_at(index, chunk, literal, anchors=()):
    start = chunk["text"].index(literal)
    return index.unit(chunk, start, start + len(literal), list(anchors))


def by_text(document):
    return {chunk["text"]: chunk for chunk in document["chunks"]}


def accepted(document, row, literal, *, unit="unknown", anchors=(), summary="五月结果为{}"):
    raw = raw_atom(row, row["text"], literal, unit=unit, summary=summary.format(literal), reference_period="May",
                   relation_anchors=list(anchors))
    blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
    atom, = passes_mod.attach_candidates([raw], document, blocks, "表格").values()
    return atom


def with_unit(atom, unit):
    atom = dict(atom, unit=unit)
    atom["id"] = validate.evidence_id(atom)
    return atom


class DisplayedCellText(unittest.TestCase):
    def test_whitelisted_formats_print_what_excel_shows(self):
        render = local_sources.xlsx_number_text
        for value, fmt, shown in (
            (0.071, PERCENT, "7.1%"), (-0.071, NEGATIVE_PERCENT, "-7.1%"), (-0.071, "0.0%;-0.0%", "-7.1%"),
            (-1234, "#,##0_);(#,##0)", "-1,234"), (-1234.5, "#,##0.00_);[Red](#,##0.00)", "-1,234.50"),
            (1234.5, ACCOUNTING, "1,235"), (-1234.5, ACCOUNTING, "-1,235"), (0, ACCOUNTING, "-"),
            (0.125, "0.00", "0.13"), (2.675, "0.00", "2.68"), (1234567.891, "#,##0.00", "1,234,567.89"),
            (5, "0", "5"), (0.00071, "0.00%", "0.07%"), (-0.5, "0%", "-50%"),
        ):
            with self.subTest(value=value, fmt=fmt):
                self.assertEqual(render(value, fmt), shown)
        self.assertEqual(render(0.5, "General"), 0.5)

    def test_unreliable_formats_are_refused(self):
        for fmt in ("$#,##0", "[$€-407] #,##0.00", "0.00E+00", "#,##0,", "0.0,,", "[>100]0", '0"x"', "@", "0.0#"):
            with self.subTest(fmt=fmt), self.assertRaises(ValueError):
                local_sources.xlsx_number_text(1, fmt)

    def test_parse_prints_displayed_values_and_leaves_text_cells_alone(self):
        document = parse(("Data", [["Country", "Share (%)"],
                                   ["Brazil", (0.071, PERCENT)], ["Chile", (-0.071, NEGATIVE_PERCENT)],
                                   ["Peru", (-1234, ACCOUNTING)], ["Note", "0.071"], ["Plain", 7.5]]))
        self.assertEqual(document["parse_status"], "parsed")
        self.assertEqual(document["parse_version"], "xlsx-local-3")
        self.assertEqual([c["text"] for c in document["chunks"]],
                         ["Country,Share (%)", "Brazil,7.1%", "Chile,-7.1%", 'Peru,"-1,234"', "Note,0.071", "Plain,7.5"])

    def test_conditional_number_format_sections_are_refused(self):
        # Excel picks the section by comparing the value, not by position.
        for value, fmt in ((200, "0.0;[>100]0"), (5, "[>=1000]#,##0;[<0]-0.0;0.00"), (-5, "[Red][<0]0.0;0"),
                           (50, "[=50]0.00;0")):
            with self.subTest(fmt=fmt), self.assertRaises(ValueError):
                local_sources.xlsx_number_text(value, fmt)
        self.assertEqual(local_sources.xlsx_number_text(-5, "0.0;[Red]-0.0"), "-5.0")

    def test_a_conditional_rule_that_changes_the_number_format_makes_the_cell_unreadable(self):
        rows = [["Item", "Value", "Other"], ["Oil", 1234.5, 7.5]]
        document = parse(("Data", rows), rules=[("Data", "B2", number_format_rule("0.0%"))])
        self.assertEqual(document["parse_status"], "partial")
        self.assertTrue(any("Data!B2 的显示格式无法可靠读取" in i for i in document["issues"]))
        self.assertFalse(any("Data!C2" in i for i in document["issues"]))
        self.assertEqual(document["chunks"][1]["text"], "Oil,,7.5")

    def test_a_conditional_rule_range_may_hold_several_areas(self):
        document = parse(("Data", [["Item", "A", "B", "C"], ["Oil", 1, 2, 3]]),
                         rules=[("Data", "A2 C2:D2", number_format_rule('0.00"x"'))])
        cells = [i.split(" ")[0] for i in document["issues"] if "显示格式无法可靠读取" in i]
        self.assertEqual(cells, ["Data!C2", "Data!D2"])

    def test_color_only_conditional_rules_do_not_reject_cells(self):
        colored = Rule(type="expression", formula=["TRUE"], dxf=DifferentialStyle(font=Font(color=Color(rgb="FFFF0000"))))
        for rule in (colored, ColorScaleRule(start_type="min", start_color="FFFFFFFF", end_type="max", end_color="FFFF0000"),
                     CellIsRule(operator="greaterThan", formula=["1"], font=Font(bold=True))):
            with self.subTest(rule=type(rule).__name__):
                document = parse(("Data", [["Item", "Value"], ["Oil", 7.5]]), rules=[("Data", "B2", rule)])
                self.assertEqual(document["parse_status"], "parsed")
                self.assertEqual(document["chunks"][1]["text"], "Oil,7.5")

    def test_unreliable_cells_are_reported_not_guessed(self):
        for fmt in ("$#,##0.00", "0.00E+00", "#,##0,"):
            with self.subTest(fmt=fmt):
                document = parse(("Data", [["Item", "Value"], ["Oil", (1234.5, fmt)]]))
                self.assertEqual(document["parse_status"], "partial")
                self.assertTrue(any("Data!B2 的显示格式无法可靠读取" in issue for issue in document["issues"]))

    def test_sheets_without_formats_read_exactly_as_before(self):
        sheets = [("Data", [["Country", "GDP", "Growth"], ["Brazil", 10, 7.5], ["Chile", 20.25, 0.071],
                            None, ["Note", "text", True]]), ("Other", [["x", 1]])]
        document = parse(*sheets)
        self.assertEqual([(c["location"], c["text"]) for c in document["chunks"]], [
            ("Data!A1:C1", "Country,GDP,Growth"), ("Data!A2:C2", "Brazil,10,7.5"), ("Data!A3:C3", "Chile,20.25,0.071"),
            ("Data!A5:C5", "Note,text,True"), ("Other!A1:B1", "x,1")])


class XlsxTableUnits(unittest.TestCase):
    def test_column_header_unit_applies_below_the_header_only(self):
        document = parse(("Data", [["Country", "GDP (USD)", "Growth (%)"], ["Brazil", 10, 7.1], ["Chile", 20, 8.3]]))
        header, brazil, chile = document["chunks"]
        index = unit_index(document)
        self.assertEqual(unit_at(index, brazil, "10")[0], "美元")
        self.assertEqual(unit_at(index, chile, "8.3")[0], "%")
        self.assertEqual(unit_at(index, chile, "8.3")[1], dict(
            chunk_id=header["chunk_id"], quote="%", quote_start=header["text"].index("%")))
        self.assertIsNone(index.unit(header, 0, 1, []))

    def test_blank_row_and_sheet_boundaries_end_a_table(self):
        document = parse(("A", [["Country", "Growth (%)"], ["Brazil", 7.1], None, ["Region", "Output"], ["North", 5]]),
                         ("B", [["Item", "Value"], ["South", 6]]))
        index, rows = unit_index(document), by_text(document)
        self.assertEqual(unit_at(index, rows["Brazil,7.1"], "7.1")[0], "%")
        self.assertIsNone(unit_at(index, rows["North,5"], "5"))
        self.assertIsNone(unit_at(index, rows["South,6"], "6"))

    def test_a_table_without_a_header_row_borrows_nothing(self):
        document = parse(("A", [["Brazil", 7.1], ["Chile", 8.3]], ), ("B", [["Item", "Rate (%)"], ["x", 1]]))
        index, rows = unit_index(document), by_text(document)
        self.assertIsNone(unit_at(index, rows["Brazil,7.1"], "7.1"))
        self.assertIsNone(unit_at(index, rows["Chile,8.3"], "8.3"))

    def test_two_header_rows_give_each_column_its_nearest_unit(self):
        document = parse(("A", [["Group", "Trade", "Prices"], ["Country", "(USD)", "(%)"], ["Brazil", 10, 7.1]]))
        index, row = unit_index(document), document["chunks"][2]
        self.assertEqual(unit_at(index, row, "10")[0], "美元")
        self.assertEqual(unit_at(index, row, "7.1")[0], "%")

    def test_row_label_unit_serves_columns_without_one_and_conflicts_are_left_for_review(self):
        document = parse(("A", [["Item", "Base", "Latest (USD)"], ["Oil (%)", 5, 6], ["Gas (USD)", 7, 8]]))
        index, rows = unit_index(document), by_text(document)
        self.assertEqual(unit_at(index, rows["Oil (%),5,6"], "5")[0], "%")
        self.assertIsNone(unit_at(index, rows["Oil (%),5,6"], "6"))
        self.assertEqual(unit_at(index, rows["Gas (USD),7,8"], "8")[0], "美元")

    def test_unrecognized_header_units_are_left_for_review(self):
        document = parse(("A", [["Country", "Growth (% yoy)"], ["Brazil", 7.1]]))
        self.assertIsNone(unit_at(unit_index(document), document["chunks"][1], "7.1"))

    def test_a_large_sheet_indexes_each_row_once(self):
        document = parse(("A", [["Country", "Growth (%)"], *[[f"C{i}", i] for i in range(3000)]]))
        index = unit_index(document)
        self.assertEqual(len(index.rows), 3001)
        self.assertEqual(index.unit(document["chunks"][-1], len("C2999,"), len("C2999,2999"), [])[0], "%")


class XlsxValidation(unittest.TestCase):
    def setUp(self):
        self.document = parse(("A", [["Country", "Growth (%)", "Population (人)"],
                                     ["Brazil", (0.071, PERCENT), 213], ["Chile", 8.3, "9.1%"]]))
        self.blocks = {chunk["chunk_id"]: chunk for chunk in self.document["chunks"]}
        self.brazil, self.chile = self.document["chunks"][1:]

    def issues(self, atom, row):
        return validate.atom_issues(self.document, atom, row, self.blocks)

    def test_a_displayed_percent_takes_its_unit_from_the_header(self):
        atom = accepted(self.document, self.brazil, "7.1%")
        self.assertEqual(atom["unit"], "%")
        self.assertEqual(self.issues(atom, self.brazil), [])
        self.assertIn(validate.UNIT_CONTEXT_ERROR, self.issues(with_unit(atom, "美元"), self.brazil))

    def test_the_stored_fraction_is_not_a_citable_percent(self):
        atom = accepted(self.document, self.brazil, "7.1%")
        stored = dict(atom, value=0.071, value_literal="0.071")
        stored["id"] = validate.evidence_id(stored)
        self.assertTrue(self.issues(stored, self.brazil))

    def test_a_printed_cell_unit_beats_the_column_header(self):
        raw = raw_atom(self.chile, self.chile["text"], "9.1%", summary="占比9.1%")
        atom, = passes_mod.attach_candidates([raw], self.document, self.blocks, "表格").values()
        self.assertEqual(atom["unit"], "%")
        self.assertEqual(self.issues(atom, self.chile), [])

    def test_a_unit_cell_cited_from_another_table_is_dropped(self):
        document = parse(("A", [["Country", "Growth"], ["Brazil", 7.1], None, ["单位", "%"]]))
        rows = by_text(document)
        index = unit_index(document)
        source = rows["单位,%"]
        anchor = dict(chunk_id=source["chunk_id"], quote="%", quote_start=source["text"].index("%"))
        self.assertEqual(index.local_anchors(rows["Brazil,7.1"], [anchor]), [])
        same = parse(("A", [["Country", "Growth"], ["单位", "%"], ["Brazil", 7.1]]))
        same_rows = by_text(same)
        anchor = dict(chunk_id=same_rows["单位,%"]["chunk_id"], quote="%", quote_start=2)
        self.assertEqual(unit_index(same).local_anchors(same_rows["Brazil,7.1"], [anchor], 7), [anchor])

    def test_a_unit_anchor_from_another_column_cannot_vouch_for_this_column(self):
        document = parse(("A", [["Country", "Growth", "Output"], ["单位", "%", "万吨"], ["Brazil", 7.1, 5]]))
        rows = by_text(document)
        source, row = rows["单位,%,万吨"], rows["Brazil,7.1,5"]
        percent = dict(chunk_id=source["chunk_id"], quote="%", quote_start=source["text"].index("%"))
        index = unit_index(document)
        self.assertEqual(index.local_anchors(row, [percent], row["text"].index("5")), [])
        self.assertEqual(index.local_anchors(row, [percent], row["text"].index("7.1")), [percent])
        self.assertEqual(unit_at(index, row, "7.1", [percent])[0], "%")
        self.assertIsNone(unit_at(index, row, "5", [percent]))

    def test_a_row_label_still_completes_a_compound_unit(self):
        document = parse(("A", [["Item", "Value"], ["油价 (美元/吨)", 100]]))
        row = document["chunks"][1]
        anchor = dict(chunk_id=row["chunk_id"], quote="美元/吨", quote_start=row["text"].index("美元/吨"))
        atom = accepted(document, row, "100", unit="美元/吨", anchors=[anchor], summary="油价为{}")
        blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
        self.assertEqual(validate.atom_issues(document, atom, row, blocks), [])


class XlsxVersionContract(unittest.TestCase):
    ROWS = [["Country", "Growth (%)"], ["Brazil", 7.1]]

    def project(self, temp, *, parse_version=None, name="table.xlsx"):
        project = Path(temp)
        (project / "sources").mkdir()
        (project / "sources" / name).write_bytes(workbook(("A", self.ROWS)))
        return project

    def bundle(self, project, job, atom_unit):
        document = retrieve.read_parse(project / "library", job)
        row = document["chunks"][1]
        atom = accepted(document, row, "7.1")
        atom = with_unit(atom, atom_unit) if atom_unit != atom["unit"] else atom
        return information.identify(dict(
            atom_version=validate.ATOM_VERSION, parse_checksum=job["parse_checksum"],
            retrieval_version=retrieve.RETRIEVE_VERSION, review_method="same_context",
            review_provenance=dict(origin="离线测试"), evidence=[atom],
            reviews=[review_record(chunk, [atom] if chunk is row else []) for chunk in document["chunks"]]))

    def old_parse(self):
        return patch.dict(common.PARSE_VERSIONS, {"xlsx-local": "xlsx-local-2"})

    def test_versions(self):
        self.assertEqual(common.PARSE_VERSIONS["xlsx-local"], "xlsx-local-3")
        self.assertEqual(common.PREVIOUS_PARSE_VERSIONS["xlsx-local"], "xlsx-local-2")
        self.assertTrue(common.supported_parse_version("xlsx-local", "xlsx-local-2"))
        self.assertFalse(common.supported_parse_version("xlsx-local", "xlsx-local-1"))

    def test_a_current_plan_applies_the_header_unit_at_commit(self):
        with TemporaryDirectory() as temp:
            project = self.project(temp)
            job, = retrieve.plan(project, "new")["jobs"]
            self.assertEqual(job["parse_version"], "xlsx-local-3")
            with self.assertRaises(retrieve.SubmissionReviewError):
                retrieve.commit(project, "new", job["key"], self.bundle(project, job, "美元"))
            retrieve.commit(project, "new", job["key"], self.bundle(project, job, "%"))

    def test_an_older_plan_resumes_under_its_own_contract(self):
        with TemporaryDirectory() as temp:
            project = self.project(temp)
            with self.old_parse():
                job, = retrieve.plan(project, "old")["jobs"]
            self.assertEqual(job["parse_version"], "xlsx-local-2")
            # The stored-value parse never had column-header units, so the header cannot vouch for one.
            with self.assertRaises(retrieve.SubmissionReviewError):
                retrieve.commit(project, "old", job["key"], self.bundle(project, job, "%"))
            retrieve.commit(project, "old", job["key"], self.bundle(project, job, "unknown"))
            document = retrieve.read_parse(project / "library", job)
            self.assertEqual(document["parse_version"], "xlsx-local-2")
            self.assertEqual(unit_index(document).rows, {})

    def test_a_new_plan_does_not_read_older_parse_evidence(self):
        with TemporaryDirectory() as temp:
            project = self.project(temp)
            with self.old_parse():
                job, = retrieve.plan(project, "old")["jobs"]
            retrieve.commit(project, "old", job["key"], self.bundle(project, job, "unknown"))
            fresh = retrieve.plan(project, "new")
            self.assertEqual(fresh["jobs"][0]["action"], "scan")
            self.assertEqual(fresh["jobs"][0]["parse_version"], "xlsx-local-3")
            self.assertEqual(fresh["metrics"]["quarantined"], 0)

    def test_reuse_and_commit_agree_on_the_same_record(self):
        for unit, expected in (("%", "reuse"), ("美元", "scan")):
            with self.subTest(unit=unit), TemporaryDirectory() as temp:
                project = self.project(temp)
                job, = retrieve.plan(project, "first")["jobs"]
                bundle = self.bundle(project, job, unit)
                common.save_record(retrieve.evidence_path(project / "library", job), bundle)
                self.assertEqual(retrieve.plan(project, "again")["jobs"][0]["action"], expected)


if __name__ == "__main__":
    unittest.main()
