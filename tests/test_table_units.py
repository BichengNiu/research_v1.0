"""Table column-header units shared by PDF grids and CSV/TSV files."""
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_core import common, information, ingest, retrieve, validate
from research_app.stages.extraction import batches as batches_mod, contracts, passes as passes_mod, protocol
from test_extraction_quality import raw_atom, review_record


def table(text, name="sources/table.csv"):
    document = ingest.parse_document(text.encode("utf-8"), name)
    assert document["parse_status"] == "parsed", document["issues"]
    return document


def rows_by_text(document):
    return {chunk["text"]: chunk for chunk in document["chunks"]}


def unit_at(index, chunk, literal):
    start = chunk["text"].index(literal)
    return index.unit(chunk, start, start + len(literal), [])


def accepted(document, row, literal, *, unit="unknown", anchors=(), summary="五月结果为{}"):
    """The host-completed candidate for one bare table cell."""
    raw = raw_atom(row, row["text"], literal, unit=unit, summary=summary.format(literal), reference_period="May",
                   relation_anchors=list(anchors))
    blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
    atom, = passes_mod.attach_candidates([raw], document, blocks, "表格").values()
    return atom


class TableUnitRules(unittest.TestCase):
    def test_column_header_unit_applies_below_it_and_never_to_the_header(self):
        document = table("Country,GDP (USD),Growth (%)\nBrazil,10,7.1\nChile,20,8.3\n")
        header, brazil, chile = document["chunks"]
        index = validate.TableUnitIndex(document["chunks"])
        self.assertEqual(unit_at(index, brazil, "10")[0], "美元")
        self.assertEqual(unit_at(index, chile, "8.3")[0], "%")
        self.assertEqual(unit_at(index, chile, "8.3")[1], dict(
            chunk_id=header["chunk_id"], quote="%", quote_start=header["text"].index("%")))

    def test_tsv_uses_the_same_rules(self):
        document = table("Country\tGrowth (%)\nBrazil\t7.1\n", "sources/table.tsv")
        index = validate.TableUnitIndex(document["chunks"])
        self.assertEqual(unit_at(index, document["chunks"][1], "7.1")[0], "%")

    def test_a_blank_line_ends_the_table_and_its_header_units(self):
        for separator in ("\n\n", "\n,,\n", "\n  \n\n"):
            with self.subTest(separator=repr(separator)):
                document = table("Country,Growth (%)\nBrazil,7.1" + separator + "Region,Output\nNorth,5\n")
                index = validate.TableUnitIndex(document["chunks"])
                by_text = rows_by_text(document)
                self.assertEqual(unit_at(index, by_text["Brazil,7.1"], "7.1")[0], "%")
                self.assertIsNone(unit_at(index, by_text["North,5"], "5"))

    def test_a_multiline_quoted_cell_keeps_the_table_continuous(self):
        document = table('Country,Growth (%)\n"Brazil\nnorth",7.1\nChile,8.3\n')
        self.assertEqual(document["chunks"][1]["location"], "lines 2-3")
        index = validate.TableUnitIndex(document["chunks"])
        self.assertEqual(unit_at(index, document["chunks"][2], "8.3")[0], "%")

    def test_a_table_without_a_header_row_borrows_nothing(self):
        document = table("Brazil,7.1\nChile,8.3\n")
        index = validate.TableUnitIndex(document["chunks"])
        self.assertIsNone(unit_at(index, document["chunks"][1], "8.3"))
        # Another table's header does not reach back over a blank line either.
        document = table("Brazil,7.1\n\nCountry,Growth (%)\nChile,8.3\n")
        index = validate.TableUnitIndex(document["chunks"])
        self.assertEqual(unit_at(index, document["chunks"][2], "8.3")[0], "%")
        self.assertIsNone(unit_at(index, document["chunks"][0], "7.1"))

    def test_two_header_rows_and_stacked_headers(self):
        document = table("Country,Growth,Debt\n单位,%,美元\nBrazil,7.1,10\n"
                         "Country,Growth\nunits,美元\nChile,8.3\n")
        index = validate.TableUnitIndex(document["chunks"])
        by_text = rows_by_text(document)
        # The unit row keeps the group row's columns; the stacked second header only governs rows below it.
        self.assertEqual(unit_at(index, by_text["Brazil,7.1,10"], "7.1")[0], "%")
        self.assertEqual(unit_at(index, by_text["Brazil,7.1,10"], "10")[0], "美元")
        self.assertEqual(unit_at(index, by_text["Chile,8.3"], "8.3")[0], "美元")

    def test_unrecognized_header_units_are_left_for_review(self):
        document = table("Country,Growth (% yoy),Output (tonnes)\nBrazil,7.1,10\n")
        index = validate.TableUnitIndex(document["chunks"])
        self.assertIsNone(unit_at(index, document["chunks"][1], "7.1"))
        self.assertIsNone(unit_at(index, document["chunks"][1], "10"))

    def test_percent_of_a_denominator_anchors_only_the_percent_sign(self):
        document = table("Country,Debt (% of GDP)\nBrazil,71.2\n")
        index = validate.TableUnitIndex(document["chunks"])
        unit, anchor = unit_at(index, document["chunks"][1], "71.2")
        self.assertEqual((unit, anchor["quote"]), ("%", "%"))
        self.assertEqual(document["chunks"][0]["text"][anchor["quote_start"]], "%")

    def test_row_label_unit_is_used_when_the_column_has_none(self):
        document = table("Item,2025\nGDP growth (%),7.1\n")
        index = validate.TableUnitIndex(document["chunks"])
        self.assertEqual(unit_at(index, document["chunks"][1], "7.1")[0], "%")

    def test_column_and_row_label_units_that_disagree_are_left_for_review(self):
        document = table("Item,Amount (USD)\nGrowth (%),7.1\n")
        index = validate.TableUnitIndex(document["chunks"])
        self.assertIsNone(unit_at(index, document["chunks"][1], "7.1"))
        # Agreeing declarations (alias spelling) are not a conflict.
        document = table("Item,Share (%)\nGrowth (percent),7.1\n")
        index = validate.TableUnitIndex(document["chunks"])
        self.assertEqual(unit_at(index, document["chunks"][1], "7.1")[0], "%")

    def test_conflicting_pdf_column_and_row_label_units_are_left_for_review(self):
        rows = [dict(chunk_id=f"CH{i:024x}", location=f"page 1/table 1/row {i + 1}", kind="csv_row", text=text, page=1)
                for i, text in enumerate(("Item,Amount (USD)", "Growth (%),7.1", "Output,3"))]
        index = validate.TableUnitIndex(rows)
        self.assertIsNone(unit_at(index, rows[1], "7.1"))
        self.assertEqual(unit_at(index, rows[2], "3")[0], "美元")

    def test_large_table_cells_are_parsed_once(self):
        text = "Country,Growth (%)\n" + "".join(f"C{i},{i}.5\n" for i in range(4000))
        document = table(text)
        started = time.monotonic()
        index = validate.TableUnitIndex(document["chunks"])
        for chunk in document["chunks"][1::400]:
            self.assertEqual(unit_at(index, chunk, chunk["text"].split(",")[1])[0], "%")
        self.assertLess(time.monotonic() - started, 5)


class TableUnitValidation(unittest.TestCase):
    def test_header_unit_is_attached_and_a_conflicting_unit_is_rejected(self):
        document = table("Country,Growth (%)\nBrazil,7.1\n")
        header, row = document["chunks"]
        blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
        atom = accepted(document, row, "7.1")
        self.assertEqual(atom["unit"], "%")
        self.assertIn(header["chunk_id"], [anchor["chunk_id"] for anchor in atom["relation_anchors"]])
        self.assertEqual(validate.atom_issues(document, atom, row, blocks), [])
        wrong = dict(atom, unit="美元")
        wrong["id"] = validate.evidence_id(wrong)
        self.assertIn(validate.UNIT_CONTEXT_ERROR, validate.atom_issues(document, wrong, row, blocks))
        # An unknown unit stays valid: the reviewer sees the unreadable declaration.
        unknown = dict(atom, unit="unknown")
        unknown["id"] = validate.evidence_id(unknown)
        self.assertEqual(validate.atom_issues(document, unknown, row, blocks), [])

    def test_a_printed_cell_unit_beats_the_column_header(self):
        document = table("Country,Population (人)\nBrazil,7.1%\n")
        row = document["chunks"][1]
        blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
        atom = passes_mod.attach_candidates([raw_atom(row, row["text"], "7.1%", summary="占比7.1%")],
                                            document, blocks, "表格")
        atom, = atom.values()
        self.assertEqual(atom["unit"], "%")
        self.assertEqual(validate.atom_issues(document, atom, row, blocks), [])

    def test_an_unconflicted_table_without_header_units_validates_as_before(self):
        document = table("Country,Growth\nBrazil,7.1\n")
        row = document["chunks"][1]
        blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
        atom = accepted(document, row, "7.1")
        self.assertEqual(atom["unit"], "unknown")
        self.assertEqual(validate.atom_issues(document, atom, row, blocks), [])

    def test_a_unit_row_anchor_works_in_its_own_table_only(self):
        document = table("Country,Growth\n单位,%\nBrazil,7.1\n\nCountry,Growth\nChile,8.3\n")
        by_text = rows_by_text(document)
        unit_row, brazil, chile = by_text["单位,%"], by_text["Brazil,7.1"], by_text["Chile,8.3"]
        blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
        source = dict(chunk_id=unit_row["chunk_id"], quote="%", quote_start=unit_row["text"].index("%"))
        # The unit row is a header row of its own table, so the host derives its unit for the table's rows.
        atom = accepted(document, brazil, "7.1")
        self.assertEqual((atom["unit"], source in atom["relation_anchors"]), ("%", True))
        self.assertEqual(validate.atom_issues(document, atom, brazil, blocks), [])
        # A model anchor into the other table cannot vouch for a unit here.
        borrowed = dict(chunk_id=unit_row["chunk_id"], quote="%", quote_start=unit_row["text"].index("%"))
        raw = raw_atom(chunk := chile, chile["text"], "8.3", unit="%", summary="结果为8.3", reference_period="May",
                       relation_anchors=[borrowed])
        candidate, = passes_mod.attach_candidates([raw], document, blocks, "表格").values()
        self.assertIn(validate.UNIT_CONTEXT_ERROR, validate.atom_issues(document, candidate, chunk, blocks))

    def test_a_unit_anchor_from_another_column_cannot_vouch_for_this_column(self):
        csv = table("Country,Growth (%),Output\nBrazil,7.1,10\n")
        tsv = table("Country\tGrowth (%)\tOutput\nBrazil\t7.1\t10\n", "sources/table.tsv")
        pdf_rows = [dict(chunk_id=f"CH{i:024x}", location=f"page 1/table 1/row {i + 1}", kind="csv_row", text=text, page=1)
                    for i, text in enumerate(("Country,Growth (%),Output", "Brazil,7.1,10"))]
        pdf = dict(source="sources/grid.pdf", source_hash="sha256:" + "a" * 64, backend="pdf-local",
                   parse_status="parsed", chunks=pdf_rows)
        for name, document in (("csv", csv), ("tsv", tsv), ("pdf", pdf)):
            with self.subTest(name):
                header, row = document["chunks"]
                blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
                percent = dict(chunk_id=header["chunk_id"], quote="%", quote_start=header["text"].index("%"))
                index = validate.TableUnitIndex(document["chunks"])
                self.assertEqual(unit_at(index, row, "7.1")[0], "%")
                self.assertIsNone(unit_at(index, row, "10"))
                raw = raw_atom(row, row["text"], "10", unit="%", summary="产出为10", reference_period="May",
                               relation_anchors=[percent])
                atom, = passes_mod.attach_candidates([raw], document, blocks, "表格").values()
                self.assertIn(validate.UNIT_CONTEXT_ERROR, validate.atom_issues(document, atom, row, blocks))
                unknown = dict(atom, unit="unknown")
                unknown["id"] = validate.evidence_id(unknown)
                self.assertEqual(validate.atom_issues(document, unknown, row, blocks), [])

    def test_a_row_label_anchor_still_supports_a_compound_unit_in_its_row(self):
        label = "油价 (美元/吨)"
        csv = table(f"Item,Value\n{label},100\n")
        tsv = table(f"Item\tValue\n{label}\t100\n", "sources/table.tsv")
        pdf_rows = [dict(chunk_id=f"CH{i:024x}", location=f"page 1/table 1/row {i + 1}", kind="csv_row", text=text, page=1)
                    for i, text in enumerate(("Item,Value", f"{label},100"))]
        pdf = dict(source="sources/grid.pdf", source_hash="sha256:" + "a" * 64, backend="pdf-local",
                   parse_status="parsed", chunks=pdf_rows)
        for name, document in (("csv", csv), ("tsv", tsv), ("pdf", pdf)):
            with self.subTest(name):
                header, row = document["chunks"]
                blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
                anchor = dict(chunk_id=row["chunk_id"], quote="美元/吨", quote_start=row["text"].index("美元/吨"))
                raw = raw_atom(row, row["text"], "100", unit="美元/吨", summary="油价为100", reference_period="May",
                               relation_anchors=[anchor])
                atom, = passes_mod.attach_candidates([raw], document, blocks, "表格").values()
                self.assertEqual(validate.atom_issues(document, atom, row, blocks), [])

    def test_a_column_without_a_header_unit_falls_back_to_its_row_label_unit(self):
        document = table("Item,Growth (%),Output\nOutput value (USD),7.1,10\n")
        index = validate.TableUnitIndex(document["chunks"])
        # Growth has a column unit and a row-label unit that disagree; Output only has the row label.
        self.assertIsNone(unit_at(index, document["chunks"][1], "7.1"))
        self.assertEqual(unit_at(index, document["chunks"][1], "10")[0], "美元")

    def test_html_tables_keep_separately_quoted_units(self):
        document = ingest.parse_document(
            b"<p>Units: %</p><table><tr><th>Year</th><th>Growth (USD)</th></tr>"
            b"<tr><td>2025</td><td>7.1</td></tr></table>", "sources/table.html")
        self.assertFalse(validate.TableUnitIndex(document["chunks"]).rows)
        declaration, header, row = document["chunks"]
        blocks = {chunk["chunk_id"]: chunk for chunk in document["chunks"]}
        raw = raw_atom(row, row["text"], "7.1", unit="%", relation_anchors=[
            dict(chunk_id=declaration["chunk_id"], quote="%", quote_start=declaration["text"].index("%"))])
        atom, = passes_mod.attach_candidates([raw], document, blocks, "HTML 表格").values()
        self.assertEqual(validate.atom_issues(document, atom, row, blocks), [])

    def test_a_pdf_conversion_row_outside_a_grid_keeps_the_text_unit_note(self):
        note, row = [dict(chunk_id=f"CH{i:024x}", location=location, kind=kind, text=text, page=1)
                     for i, (location, kind, text) in enumerate((
                         ("page 1/block 1", "text_block", "Units: %"), ("page 1/block 2", "csv_row", "May,7.1")))]
        document = dict(source="sources/grid.pdf", source_hash="sha256:" + "a" * 64, backend="pdf-local",
                        parse_status="parsed", chunks=[note, row])
        index = validate.TableUnitIndex(document["chunks"])
        self.assertFalse(index.rows)
        source = dict(chunk_id=note["chunk_id"], quote="%", quote_start=note["text"].index("%"))
        self.assertEqual(index.local_anchors(row, [source]), [source])


class TableUnitCache(unittest.TestCase):
    def cached_project(self, temp, text, atom_rows):
        project = Path(temp)
        (project / "sources").mkdir()
        (project / "sources" / "table.csv").write_bytes(text.encode("utf-8"))
        job, = retrieve.plan(project, "initial")["jobs"]
        document = retrieve.read_parse(project / "library", job)
        atoms = [atom_rows(document)]
        reviews = [review_record(chunk, [a for a in atoms if a["chunk_id"] == chunk["chunk_id"]])
                   for chunk in document["chunks"]]
        bundle = information.identify(dict(atom_version=validate.ATOM_VERSION, parse_checksum=job["parse_checksum"],
            retrieval_version=retrieve.RETRIEVE_VERSION, review_method="same_context",
            review_provenance=dict(origin="已验收 CSV"), evidence=atoms, reviews=reviews))
        cache = retrieve.evidence_path(project / "library", job)
        common.save_record(cache, bundle)
        return project, cache

    def test_an_older_record_citing_its_own_standalone_unit_row_is_reused(self):
        text = "Country,Growth\n单位,%\nBrazil,7.1\n"

        def old_atom(document):
            unit_row, row = document["chunks"][1:]
            source = dict(chunk_id=unit_row["chunk_id"], quote="%", quote_start=unit_row["text"].index("%"))
            atom = accepted(document, row, "7.1", unit="%", anchors=[source])
            old = dict(atom, relation_anchors=[source], summary="五月结果为7.1%")
            old["id"] = validate.evidence_id(old)
            return old

        with TemporaryDirectory() as temp:
            project, cache = self.cached_project(temp, text, old_atom)
            before = cache.read_bytes()
            plan = retrieve.plan(project, "again")
            self.assertEqual(plan["jobs"][0]["action"], "reuse")
            self.assertEqual(plan["metrics"]["quarantined"], 0)
            self.assertEqual(cache.read_bytes(), before)

    def test_an_older_record_with_a_row_label_compound_unit_is_reused(self):
        text = "Item,Value\n油价 (美元/吨),100\n"

        def old_atom(document):
            row = document["chunks"][1]
            anchor = dict(chunk_id=row["chunk_id"], quote="美元/吨", quote_start=row["text"].index("美元/吨"))
            atom = accepted(document, row, "100", unit="美元/吨", anchors=[anchor], summary="油价为{}")
            old = dict(atom, relation_anchors=[*atom["relation_anchors"]])
            old["id"] = validate.evidence_id(old)
            return old

        with TemporaryDirectory() as temp:
            project, _ = self.cached_project(temp, text, old_atom)
            plan = retrieve.plan(project, "again")
            self.assertEqual(plan["jobs"][0]["action"], "reuse")
            self.assertEqual(plan["metrics"]["quarantined"], 0)

    def test_an_older_record_contradicting_the_header_unit_is_rescanned(self):
        text = "Country,Growth (%)\nBrazil,7.1\n"

        def old_atom(document):
            atom = accepted(document, document["chunks"][1], "7.1")
            old = dict(atom, unit="美元", summary="五月结果为7.1美元")
            old["id"] = validate.evidence_id(old)
            return old

        with TemporaryDirectory() as temp:
            project, cache = self.cached_project(temp, text, old_atom)
            plan = retrieve.plan(project, "again")
            self.assertEqual(plan["jobs"][0]["action"], "scan")
            self.assertEqual(plan["metrics"]["quarantined"], 1)

    def test_reuse_and_commit_agree_on_the_same_record(self):
        text = "Country,Growth (%)\nBrazil,7.1\n"
        document = table(text)
        row = document["chunks"][1]
        atom = accepted(document, row, "7.1")
        for candidate, expected in ((atom, "reuse"), (dict(atom, unit="美元"), "scan")):
            candidate = dict(candidate)
            candidate["id"] = validate.evidence_id(candidate)
            with self.subTest(expected=expected), TemporaryDirectory() as temp:
                project, _ = self.cached_project(temp, text, lambda _document, atom=candidate: atom)
                self.assertEqual(retrieve.plan(project, "again")["jobs"][0]["action"], expected)


class TableUnitReview(unittest.TestCase):
    def setUp(self):
        self.document = table("Country,Growth (%)\n" + "".join(f"C{i},{i}\n" for i in range(30)) + "Brazil,7.1\n")
        self.header = self.document["chunks"][0]
        self.row = self.document["chunks"][-1]

    def generate(self):
        def generate(prompt, payload, **options):
            return protocol.compact_atom_call(prompt, payload, model_name="gpt-6-luna",
                                              reasoning_effort="low", **options)

        generate.execution_identity = [contracts.COMPACT_ATOM_PROTOCOL]
        return generate

    def review(self, candidate):
        seen = []

        def respond(_prompt, request, **_options):
            seen.append(request)
            return {"reviews": {"1": {"reason": "原表及单位核对通过", "edits": []}}}

        bundle = dict(atom_version=validate.ATOM_VERSION, parse_checksum="fixture",
                      retrieval_version=retrieve.RETRIEVE_VERSION, review_method="same_context",
                      review_provenance=dict(origin="离线测试", protocol="direct-review"), evidence=[], reviews=[])
        cid = self.row["chunk_id"]
        with patch.object(protocol.chatgpt, "generate", side_effect=respond):
            result = passes_mod.review_atoms(self.document, [self.row], [], {candidate["id"]: candidate},
                {cid: "原表"}, bundle, [], self.generate(), report_label="表格",
                show_stage=lambda *_args, **_kwargs: None)
        return seen[0], result

    def test_a_header_row_far_outside_the_batch_reaches_the_request(self):
        atom = accepted(self.document, self.row, "7.1")
        # A saved candidate predating the host's unit anchor is completed before the request is built.
        saved = dict(atom, unit="unknown", relation_anchors=[])
        request, result = self.review(saved)
        self.assertTrue(any("Growth (%)" in excerpt
                            for block in request["context"].values() for excerpt in block["excerpts"].values()))
        self.assertEqual(request["first"][0]["relation_anchors"], [{"chunk_id": "c1", "quote": "%"}])
        self.assertEqual(result[self.row["chunk_id"]]["evidence"][0]["unit"], "%")


class TableUnitCheckpoint(unittest.TestCase):
    def test_resumed_blocks_are_judged_by_the_current_rules(self):
        document = table("Country,Growth (%)\nBrazil,7.1\nChile,8.3\n")
        header, brazil, chile = document["chunks"]
        good = accepted(document, brazil, "7.1")
        bad = dict(accepted(document, chile, "8.3"), unit="美元")
        bad["id"] = validate.evidence_id(bad)
        job = dict(parse_checksum="fixture")

        def generate(*_args, **_options):
            raise AssertionError("no model call")

        generate.execution_identity = ["offline"]

        def result(chunk, atoms):
            row = review_record(chunk, atoms)
            row["review_receipt"] = validate.review_record_hash(row, atoms)
            return dict(evidence=atoms, reviews=[row])

        with TemporaryDirectory() as temp:
            checkpoint = Path(temp)
            work = batches_mod.prepare_atom_work(document, job, [], checkpoint, generate, "表格")
            path = work["tasks"][0]["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            common.save_record(path, dict(accepted={brazil["chunk_id"]: result(brazil, [good]),
                                                    chile["chunk_id"]: result(chile, [bad])}))
            work = batches_mod.prepare_atom_work(document, job, [], checkpoint, generate, "表格")
            self.assertEqual(set(work["tasks"][0]["record"]["accepted"]), {brazil["chunk_id"]})
            self.assertEqual(set(common.load_record(path)["accepted"]), {brazil["chunk_id"]})


if __name__ == "__main__":
    unittest.main()
