"""Units are the model's judgement: the program only checks the printed text and marks doubts."""
from contextlib import closing, contextmanager, nullcontext
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app import chatgpt, host, intake as intake_mod, jobs as jobs_mod, library_ingest, library_projects
from research_app import library_transfer, projects as projects_mod, storage
from research_app.stages.extraction import batches as batches_mod, contracts, passes, protocol
from research_app.stages.synthesis import collaboration as collaboration_mod
from research_core import common, ingest, report, retrieve, selection, validate
from research_core.document import attribution, coverage, review
from test_atom_workflow import (block_numbers, block_text, extract_bundle, fixture_collaboration, retrieve_with_model,
                                staged_project, wire_atom, wire_reviews, word_document)
from test_shared_catalog_ui import UI_SECRET, run_inline
from test_streamlit_workflow import intake_fixture
from test_synthesize import candidate, model_draft, section_model
from ui_fixture import LoggedInSubscriptions

TEXT = "Output rose 4% in 2024.\n\nExports were 5 million barrels."


def claim(chunk, summary, **values):
    atom = dict(chunk_id=chunk["chunk_id"], quote=chunk["text"], quote_start=0, summary=summary,
                subjects=["oil"], geography="unknown", indicator="output", reference_period="unknown",
                value=None, unit=None, qualifier=None, basis=None, publication_date=None,
                original_institution=None, information_type="事实数据", information_subtype="变化数据",
                classification_reason="Matches source wording", attribute_tags=[], relation_anchors=[])
    return dict(atom, **values)


def fake_model(numbers, seen=None):
    """A first pass that extracts `numbers` by source text, and a reviewer that changes nothing."""
    def reply(prompt, data):
        if not prompt.startswith("Extract"):
            if seen is not None:
                seen.append(data)
            return {"numbers": {}} if prompt.startswith("Adjudicate") else wire_reviews(data, "Checked")
        atoms = []
        for key in data["target"]:
            for text, summary, values in numbers:
                if text in block_text(data, key):
                    source = next(number for number, row in block_numbers(data, key).items()
                                  if values["value_literal"] in row["token"])
                    details = dict(values)
                    details.pop("information_type", None)
                    atoms.append(wire_atom(source, summary, details.pop("information_subtype", "变化数据"), **details))
        return {"evidence": atoms, "reasons": dict.fromkeys(data["target"], "Reviewed")}
    return reply


GOOD = ("4%", "Output rose 4%", dict(value="4", value_literal="4%", unit="%", reference_period="2024"))
EXPORTS = ("barrels", "Exports were 5 million barrels",
           dict(value="5", value_literal="5", unit="million barrels"))


def extracted(folder, generate):
    state = projects_mod.read_project(folder)
    state.update(retrieve_run="catalog", feedback=[], correct=[])
    retrieve_with_model(folder, state, generate)
    projects_mod.save(folder / "state.json", state)
    _, audit, atoms, _ = retrieve.read_publication(folder, "catalog")
    notes = [row for profile in audit["profiles"] for row in profile["coverage"].get("unresolved", [])]
    return audit, list(atoms.values()), notes


def compact_review_rows(rows):
    return [dict(block=key, **row) for key, row in rows.items()]


class UnitDoubt(unittest.TestCase):
    def test_compound_unit_surrounding_its_number(self):
        atom = dict(value="9.8", value_literal="9.8", unit="USD billion", relation_anchors=[])
        self.assertFalse(common.unit_doubt(dict(atom, quote="Revenue was USD 9.8 billion.")))
        self.assertFalse(common.unit_doubt(dict(atom, value_literal="9.8 billion", quote="Revenue was USD 9.8 billion.")))
        self.assertTrue(common.unit_doubt(dict(atom, quote="USD 9.8 million and 3 billion people.")))

    def test_unit_printed_in_quote_or_anchor_is_not_doubted(self):
        base = dict(value="5", value_literal="5", quote="Exports were 5 million barrels.", relation_anchors=[])
        self.assertFalse(common.unit_doubt(dict(base, unit="million barrels")))
        self.assertFalse(common.unit_doubt(dict(base, unit="Million Barrels")))
        self.assertTrue(common.unit_doubt(dict(base, unit="tonnes")))
        self.assertFalse(common.unit_doubt(dict(base, unit="tonnes", relation_anchors=[{"quote": "(tonnes)"}])))
        self.assertFalse(common.unit_doubt(dict(base, unit="unknown")))
        self.assertFalse(common.unit_doubt(dict(base, value=None, unit=None)))
        self.assertFalse(common.unit_doubt(dict(base, unit="%", quote="Output rose 5 percent.")))
        self.assertFalse(common.unit_doubt(dict(base, unit="比例", value_literal="三分之一", quote="上涨三分之一")))

    def test_numeric_check_judges_the_number_and_never_the_unit(self):
        def issues(**change):
            found = []
            atom = dict(value="5", value_literal="5", value_start=13, unit="tonnes", relation_anchors=[])
            atom.update(change)
            validate.check_numeric(atom, "Exports were 5 million barrels.", 0, 31, found.append, "paragraph")
            return found

        self.assertEqual(issues(), [])
        self.assertEqual(issues(unit="亿美元"), [])
        self.assertIn("numeric magnitude/sign mismatch", issues(value="6"))


class DirectionAndNumbers(unittest.TestCase):
    def test_dates_are_not_listed_as_missed_numbers(self):
        for text, expected in (
            ("6 December 2026: Policy announced.", []),
            ("In 2026, output rose 4 percent to 2000 units.", ["4", "2000"]),
            ("发布于2026-12-06，产量2000吨。", ["2000"]),
            ("May 5, 2025 data: 3.5.", ["3.5"]),
        ):
            with self.subTest(text=text):
                spans = validate.numeric_spans(dict(text=text, kind="paragraph"))
                self.assertEqual([token for _, _, token in spans], expected)

    def test_date_rules_never_absorb_a_quantity(self):
        for kind, text, expected in (
            ("paragraph", "2024年增长4%，2025年增长5%。", ["4%", "5%"]),
            ("paragraph", "产量增长45，2025年继续。", ["45"]),
            ("paragraph", "工期3.5年。", ["3.5"]),
            ("csv_row", "GDP,4.5,2025年", ["4.5"]),
            ("csv_row", "GDP,45,12月", ["45"]),
            ("csv_row", "GDP,4,2025年", ["4"]),
            ("paragraph", "8、9月下降3%。", ["3%"]),
            ("paragraph", "2024、2025年为预测。", []),
            ("paragraph", "2024—25年度为预测。", []),
        ):
            with self.subTest(text=text):
                spans = validate.numeric_spans(dict(text=text, kind=kind))
                self.assertEqual([token for _, _, token in spans], expected)

    def test_signed_record_value_supports_the_same_cited_number(self):
        row = dict(quote="产量下降15%。", value="-15", value_literal="15%", value_direction=None)
        attribution.validate_claim_support("产量增速为-15%", ["E1"], {"E1": row}, "S1")
        with self.assertRaisesRegex(ValueError, "unsupported numbers"):
            attribution.validate_claim_support("产量增速为-16%", ["E1"], {"E1": row}, "S1")

    def test_model_direction_is_only_checked_for_a_legal_value(self):
        chunk, = ingest.parse_document("产量下降15%。".encode(), "sources/001.txt")["chunks"]
        document = dict(source="sources/001.txt", source_hash="h", chunks=[chunk])
        for direction, legal in (("down", True), ("sideways", False)):
            raw = claim(chunk, "产量下降15%", value="15", value_literal="15%", unit="%", value_direction=direction)
            atom, = passes.attach_candidates([raw], document, {chunk["chunk_id"]: chunk}, "Report").values()
            issues = validate.atom_issues(document, atom, chunk, {chunk["chunk_id"]: chunk})
            self.assertEqual("invalid value_direction" in issues, not legal)


class ExtractionKeepsAndLists(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(collaboration_mod, "run", side_effect=fixture_collaboration))

    def run_text(self, numbers, seen=None):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.enterContext(patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch.name}))
        folder = staged_project("alice", "Research", [("report.txt", TEXT.encode())], False)
        return extracted(folder, fake_model(numbers, seen))

    def test_unprinted_unit_is_stored_and_listed_with_id_and_quote(self):
        audit, atoms, notes = self.run_text([GOOD, ("barrels", EXPORTS[1], dict(EXPORTS[2], unit="tonnes"))])
        doubted, = [atom for atom in atoms if common.unit_doubt(atom)]
        self.assertEqual((doubted["value"], doubted["unit"]), ("5", "tonnes"))
        self.assertNotEqual(audit["status"], "blocked")
        note, = [row for row in notes if row.get("evidence_id") == doubted["id"]]
        self.assertIn("单位待核", note["reason"])
        self.assertIn("Exports were 5 million barrels.", note["reason"])

    def test_catalog_selection_freezes_its_unit_marks(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Research", [("report.txt", TEXT.encode())], False)
            _, atoms, _ = extracted(folder, fake_model([GOOD, ("barrels", EXPORTS[1],
                                                               dict(EXPORTS[2], unit="tonnes"))]))
            decisions = {atom["id"]: dict(role="direct", reason="Answers the question") for atom in atoms}
            catalog_hash = selection.catalog(folder, "catalog")[3]
            for run, earlier in (("before", True), ("now", False)):
                with self.subTest(run=run):
                    with patch.object(selection, "unit_doubt", return_value=False) if earlier else nullcontext():
                        selection.publish(folder, run, "catalog", "Oil", decisions, catalog_hash=catalog_hash)
                    retrieve.read_publication(folder, run)
                    selection.publish(folder, run, "catalog", "Oil", decisions, catalog_hash=catalog_hash)
                    final, _ = common.run_paths(folder, run, "retrieve")
                    page = (final / "report.html").read_text(encoding="utf-8")
                    self.assertEqual("单位待核 1 条" in page, not earlier)

    def test_wrong_number_is_retried_then_only_that_item_is_withheld(self):
        seen = []
        wrong = ("barrels", "Exports were 6 million barrels", dict(EXPORTS[2], value="6"))
        audit, atoms, notes = self.run_text([GOOD, wrong], seen)
        self.assertEqual([atom["summary"] for atom in atoms], ["Output rose 4%"])
        self.assertNotEqual(audit["status"], "blocked")
        self.assertTrue(any("未入库" in row["reason"] and "Exports were 6 million barrels" in row["reason"]
                            for row in notes), notes)
        self.assertGreaterEqual(len(seen), 3)

    def test_missed_number_is_asked_until_the_attempt_limit_then_listed(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Research", [("report.txt", TEXT.encode())], False)
            first, asked = fake_model([GOOD]), []

            def generate(prompt, data):
                if not prompt.startswith("Adjudicate"):
                    return first(prompt, data)
                asked.append([row["token"] for row in data["numbers"].values()])
                return {"numbers": {}}

            audit, atoms, notes = extracted(folder, generate)
        self.assertEqual([atom["summary"] for atom in atoms], ["Output rose 4%"])
        self.assertNotEqual(audit["status"], "blocked")
        self.assertEqual(asked, [["5"]] * contracts.ATOM_ATTEMPTS)
        self.assertTrue(any("未提取" in row["reason"] and "「5" in row["reason"] for row in notes), notes)

    def test_excluded_table_number_is_prompted_once_then_listed(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Research", [("report.docx", word_document())], False)
            seen = []

            def generate(prompt, data):
                if prompt.startswith("Extract"):
                    return {"evidence": [], "reasons": dict.fromkeys(data["target"], "None")}
                seen.append(data)
                if prompt.startswith("Adjudicate"):
                    return {"numbers": {number: dict(decision="context_only", reason="Covered elsewhere.")
                                        for number in data["numbers"]}}
                return wire_reviews(data, "Checked", edits={key: [
                    dict(op="exclude_number", id=number, decision="context_only", reason="Covered elsewhere.")
                    for number in block_numbers(data, key)] for key in data["target"]})

            audit, atoms, notes = extracted(folder, generate)
            self.assertEqual(atoms, [])
            self.assertNotEqual(audit["status"], "blocked")
            self.assertEqual([[row["token"] for row in data["numbers"].values()] for data in seen if "numeric_only" in data],
                             [["4%"]])
            self.assertTrue(any("表格数值" in row["reason"] and "4%" in row["reason"] for row in notes), notes)


def compact_extract(name, data, extraction, supplement=None, seen=None):
    """Run both passes over the compact transport: `extraction` atoms first, then `supplement` per asked number."""
    def transport(_prompt, payload, **_options):
        if "numeric_only" in payload:
            if seen is not None:
                seen.append((_prompt, payload))
            return {"numbers": {key: supplement() for key in payload["numbers"]}}
        if "first" not in payload:
            return dict(reasons={"1": "Reported figures"}, evidence=extraction)
        return {"reviews": compact_review_rows({"1": dict(reason="Checked", edits=[])})}

    document = ingest.parse_document(data, name)
    state = dict(provider="chatgpt", phase="retrieve_queued",
                 ai_settings=projects_mod.resolve_ai_settings("chatgpt"))
    with TemporaryDirectory() as scratch, patch.object(chatgpt, "local_mode", return_value=True), \
            patch.object(chatgpt, "check_login"), patch.object(chatgpt, "generate", side_effect=transport):
        bundle = extract_bundle(document, {"parse_checksum": "compact"}, [], Path(scratch),
                                jobs_mod.job_generator(state, None), report_label="Report",
                                on_progress=lambda *_, **__: None)
    audit = validate.validate(document, bundle, parsed_checksum="compact")
    return bundle["evidence"], [row["reason"] for row in audit.get("unresolved", [])]


def compact_atom(token, claim, *details):
    return {"source_id": token, "claim": claim, "subjects": ["output"], "class": "水平数据",
            "why": "Observed", "details": list(details), "relation_anchors": []}


BROKEN = {"field": "not allowed", "value": "x"}


class NumbersByPosition(unittest.TestCase):
    def test_compact_supplement_resolves_both_readings_of_partial_group(self):
        first = compact_atom('n1', 'First number', {'field': 'value', 'value': '202'},
                             {'field': 'value_literal', 'value': '202'})
        second = compact_atom('n1', 'Second number', {'field': 'value', 'value': '100'},
                              {'field': 'value_literal', 'value': '100'})
        whole = compact_atom('n1', 'Combined number', {'field': 'value', 'value': '202100'},
                             {'field': 'value_literal', 'value': '202 100'})
        for initial, supplement, expected in ((first, second, {'202', '100'}),
                                               (second, first, {'202', '100'}),
                                               (first, whole, {'202 100'}),
                                               (second, whole, {'202 100'})):
            with self.subTest(initial=initial['claim'], expected=expected):
                evidence, notes = compact_extract('sources/001.txt', b'X 202 100 Y', [initial],
                                                   lambda: {k: v for k, v in supplement.items() if k != 'source_id'})
                self.assertEqual({atom['value_literal'] for atom in evidence}, expected)
                self.assertFalse(notes, notes)

    def test_compact_supplement_cannot_hide_partial_as_metadata(self):
        first = compact_atom('n1', 'First number', {'field': 'value', 'value': '202'},
                             {'field': 'value_literal', 'value': '202'})
        seen = []
        evidence, notes = compact_extract('sources/001.txt', b'X 202 100 Y', [first],
                                           lambda: {'decision': 'metadata', 'reason': 'label'}, seen)
        self.assertTrue(evidence)
        self.assertTrue(any('202 100' in note for note in notes), notes)
        self.assertEqual(seen[0][1]['numbers']['n1']['token'], '202 100')
        self.assertIn('one number or multiple numbers', seen[0][0])

    def test_unit_is_never_read_from_the_next_cell_or_line(self):
        evidence, notes = compact_extract(
            "sources/001.tsv", b"item\tvalue\tunit\nOil\t5\tmbd\n",
            [compact_atom("n1", "Oil output was 5 mbd.", {"field": "value", "value": "5"},
                          {"field": "unit", "value": "mbd"})],
            lambda: {"decision": "context_only", "reason": "Row label."})
        self.assertEqual([(atom["value_literal"], atom["unit"]) for atom in evidence], [("5", "mbd")])
        self.assertFalse(any("未入库" in note for note in notes), notes)
        chunk = dict(text="Output was 5\nmbd later", kind="paragraph")
        self.assertFalse(protocol.printed_after(chunk, dict(start=11, token="5"), "mbd"))

    def test_item_recovered_by_the_targeted_supplement_is_not_listed(self):
        evidence, notes = compact_extract(
            "sources/001.txt", b"A was 4% and B was 6%.",
            [compact_atom("n1", "A was 4%."), compact_atom("n2", "B was 6%.", BROKEN)],
            lambda: {key: value for key, value in compact_atom("n2", "The rate of B was 6%.").items()
                     if key != "source_id"})
        self.assertEqual(sorted(atom["value"] for atom in evidence), ["4", "6"])
        self.assertFalse(any("未入库" in note for note in notes), notes)

    def test_lost_item_is_listed_despite_another_record_with_the_same_value(self):
        evidence, notes = compact_extract(
            "sources/001.txt", b"A was 4%. B was 4%.",
            [compact_atom("n1", "A was 4%."),
             compact_atom("n2", "B was 4%.", {"field": "value", "value": "4"}, BROKEN)],
            lambda: {"decision": "context_only", "reason": "Restates A."})
        self.assertEqual([atom["summary"] for atom in evidence], ["A was 4%."])
        self.assertTrue(any("未入库：B was 4%." in note for note in notes), notes)


DOUBT = dict(id="E" + "a" * 24, summary="出口为 5 百万桶", value="5", unit="吨", value_literal="5",
             quote="出口为 5 百万桶。", relation_anchors=[], source="sources/001.txt",
             location="paragraph:1", information_type="事实数据")


class Disclosure(unittest.TestCase):
    def test_synthesis_limitations_list_every_doubted_unit(self):
        clear = dict(DOUBT, id="E" + "b" * 24, unit="百万桶")
        evidence = {row["id"]: row for row in (DOUBT, clear)}
        limitations = coverage.disclosed_limitations(["单位待核：旧提示", "保留项"], {}, evidence, True, set())
        notice, = [text for text in limitations if text.startswith("单位待核：")]
        self.assertIn("「吨」", notice)
        self.assertIn("出口为 5 百万桶。", notice)
        self.assertIn("保留项", limitations)
        kept, _ = review.reconcile_review(limitations, {"unresolved": []}, set(), evidence)
        self.assertEqual(kept, limitations)
        groups = review.limitation_groups(limitations, [], lambda eid: "第1页", True)
        self.assertEqual(groups[0]["topic"], "单位待核")

    def test_downloadable_extraction_report_marks_doubted_units(self):
        page = report.evidence_report([DOUBT], {}, "provisional").decode("utf-8")
        self.assertIn("单位待核 1 条", page)
        self.assertIn("单位待核：", page)


class ExtractionPage(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"RESEARCH_ARCHIVE_DIR": scratch}))
        self.enterContext(patch.object(collaboration_mod, "run", side_effect=fixture_collaboration))

    def test_incomplete_ambiguous_number_is_not_silently_published(self):
        from streamlit.testing.v1 import AppTest

        for literal in ('202', '100'):
            with self.subTest(literal=literal), TemporaryDirectory() as scratch, patch.dict(
                    os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
                text = 'X 202 100 Y'
                folder = intake_fixture('numbers', [('report.txt', text.encode())], False)
                state = projects_mod.read_project(folder)
                intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
                projects_mod.save(folder / 'state.json', dict(state, phase='retrieve_queued'))
                item = (text, 'X value', dict(value=literal, value_literal=literal, unit='unknown'))
                first = fake_model([item])
                reviews = []
                def generator(prompt, data):
                    if prompt.startswith('Extract'):
                        return first(prompt, data)
                    reviews.append(data)
                    if prompt.startswith('Adjudicate'):
                        return {'numbers': {number: dict(decision='metadata', reason='label')
                                            for number in data['numbers']}}
                    return wire_reviews(data, 'Checked', edits={key: [
                        dict(op='exclude_number', id=number, decision='metadata', reason='label')
                        for number in block_numbers(data, key)] for key in data['target']})
                _, atoms, notes = extracted(folder, generator)
                self.assertTrue(not atoms or any('202 100' in note['reason'] for note in notes),
                                (atoms, notes))
                self.assertGreaterEqual(len(reviews), 2)
                ui = AppTest.from_file(str(jobs_mod.ROOT / 'streamlit_app.py'), default_timeout=20)
                ui.session_state['route'] = 'intake/' + folder.name
                ui.run()
                self.assertFalse(ui.exception)
                self.assertTrue(any('待核清单' in section.label and
                                    '202 100' in str(section.dataframe[0].value)
                                    for section in ui.expander if section.dataframe))

    def test_complete_ambiguous_readings_and_nonbreaking_spaces(self):
        cases = (('X 202 100 Y', ('202 100',), True),
                 ('X 202 100 Y', ('202', '100'), True),
                 ('X 202\u00a0100 Y', ('202\u00a0100',), True),
                 ('X 202\u00a0100 Y', ('202',), False))
        for text, literals, valid in cases:
            with self.subTest(text=text, literals=literals), TemporaryDirectory() as scratch, patch.dict(
                    os.environ, {'RESEARCH_DATA_DIR': scratch, 'RESEARCH_LOCAL_DEV': '1'}):
                folder = intake_fixture('numbers', [('report.txt', text.encode())], False)
                state = projects_mod.read_project(folder)
                intake_mod.bibliography(folder, state, lambda *_: {'fields': {}})
                projects_mod.save(folder / 'state.json', dict(state, phase='retrieve_queued'))
                items = [(text, 'value ' + literal, dict(value=literal, value_literal=literal, unit='unknown'))
                         for literal in literals]
                _, atoms, notes = extracted(folder, fake_model(items))
                if valid:
                    self.assertEqual({atom['value_literal'] for atom in atoms}, set(literals))
                    self.assertFalse(notes)
                else:
                    self.assertFalse(atoms)
                    self.assertTrue(notes)

    def test_unrecognized_units_are_listed_separately_without_blocking(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
                os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            folder = intake_fixture("units", [("report.txt", TEXT.encode())], False)
            state = projects_mod.read_project(folder)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            projects_mod.save(folder / "state.json", dict(state, phase="retrieve_queued"))
            extracted(folder, fake_model([(GOOD[0], GOOD[1], dict(GOOD[2], unit="tonnes")),
                                          (EXPORTS[0], EXPORTS[1], dict(EXPORTS[2], unit="unknown"))]))
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=20)
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(any("单位待核 1 条" in w.value for w in ui.warning))
            section, = [e for e in ui.expander if "未识别单位 1 条" in e.label]
            self.assertIn("Units not identified", section.label)
            self.assertIn("Exports were 5 million barrels.", section.dataframe[0].value["原文引句 / Source quote"].tolist())
            self.assertFalse(next(b for b in ui.button if b.label == "确认入库").disabled)

    def test_result_page_opens_with_the_doubted_units_and_withheld_items(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
                os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            folder = intake_fixture("单位", [("report.txt", TEXT.encode())], False)
            state = projects_mod.read_project(folder)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            projects_mod.save(folder / "state.json", dict(state, phase="retrieve_queued"))
            wrong = ("4%", "Output rose 7%", dict(GOOD[2], value="7"))
            extracted(folder, fake_model([wrong, ("barrels", EXPORTS[1], dict(EXPORTS[2], unit="tonnes"))]))
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=20)
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            warnings = [w.value for w in ui.warning]
            self.assertTrue(any("单位待核 1 条" in value for value in warnings), warnings)
            doubts, table = ui.dataframe[0].value, ui.dataframe[1].value
            self.assertEqual(doubts["单位"].tolist(), ["tonnes"])
            self.assertEqual(doubts["原文引句"].tolist(), ["Exports were 5 million barrels."])
            self.assertEqual(table["标记"].tolist(), ["⚠ 单位待核"])
            self.assertTrue(any("待核清单" in e.label for e in ui.expander))

@contextmanager
def selected_project():
    """A shared library with two doubted-unit candidates and one project whose selection was just published."""
    from streamlit.testing.v1 import AppTest

    source = "机构A预计2026年石油GDP增长6.5%。\n\n机构B预计2026年原油日产量为350万桶。".encode()
    forecast = dict(information_type="预测/估计数据", information_subtype="预测数据", reference_period="2026")
    extraction = fake_model([
        ("6.5%", "机构A预计2026年石油GDP增长6.5%。",
         dict(forecast, value="6.5", value_literal="6.5%", unit="%", original_institution="机构A")),
        ("350万桶", "机构B预计2026年原油日产量为350万桶。",
         dict(forecast, value="350", value_literal="350", unit="万桶/日", original_institution="机构B"))])

    def choose(prompt, payload):
        from selection_fixture import select
        return select(payload)

    with TemporaryDirectory() as scratch, patch.dict(os.environ, {
            "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}), \
            patch.object(jobs_mod.BackgroundWorker, "submit", run_inline):
        root = Path(scratch) / "unified"
        with patch.object(host, "model", return_value={"fields": {}}):
            batch, _ = library_ingest.initialize_batch(root, [("oil.txt", source)], provider="deepseek",
                                                       api_key="fixture-key", credential_secret=UI_SECRET)
        state = projects_mod.read_project(batch)
        intake_mod.bibliography(batch, state, lambda *_: {"fields": {}})
        projects_mod.save(batch / "state.json", dict(state, phase="retrieve_queued"))
        with patch.object(collaboration_mod, "run", side_effect=fixture_collaboration):
            extracted(batch, extraction)
            library_ingest.publish_batch(root, batch, lambda prompt, payload: {
                eid: dict(relation="pending", related_ids=[], increment="", reason="待判断")
                for eid in payload["targets"]})

        ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=60).run()
        ui.button(key="nav-new").click().run()
        next(w for w in ui.text_input if w.label == "项目名称").set_value("石油研究")
        next(w for w in ui.text_area if w.label == "研究问题").set_value("石油预测")
        ui.selectbox(key="shared-project-provider").set_value("deepseek").run()
        next(b for b in ui.button if b.label == "创建研究项目").click().run()
        with closing(storage.open_library(root / "research.db")) as db:
            pid = library_projects.list_projects(db)[0]["id"]
        projects_mod.save_project_key(library_projects.folder_for(root, pid), "fixture-key", UI_SECRET)
        with patch.object(jobs_mod, "job_generator", return_value=choose), \
                patch.object(host, "balance_available", return_value=True):
            next(b for b in ui.button if b.label == "开始查找相关信息").click().run()
        yield ui, root, pid


class ProjectPages(LoggedInSubscriptions):
    def test_selection_and_draft_review_open_with_the_doubted_units(self):
        def warned(ui):
            return any("单位待核 1 条" in warning.value for warning in ui.warning)

        with selected_project() as (ui, root, pid):
            self.assertFalse(ui.exception)
            self.assertTrue(warned(ui))
            self.assertIn("⚠ 单位待核", ui.dataframe[1].value["标记"].tolist())

            with closing(storage.open_library(root / "research.db")) as db:
                run = library_projects.read_state(db, pid)["catalog_run"]
            _, _, evidence, _ = library_projects.read_selection(root, pid, run)
            compiled, markdown = candidate(evidence)

            def write(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": []}
                return model_draft(compiled, markdown)

            next(b for b in ui.button if b.label == "下一步：信息综合").click().run()
            next(w for w in ui.text_area if w.label == "综合目标与用途").set_value("归纳石油预测")
            with patch.object(jobs_mod, "job_generator", return_value=section_model(write)):
                next(w for w in ui.button if w.label == "开始综合").click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(warned(ui), [w.value for w in ui.warning])
            self.assertTrue(any(item.label == '疑似重复清单' for item in ui.expander))
            next(b for b in ui.button if b.label == "确认交付").click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(warned(ui), [w.value for w in ui.warning])
            self.assertTrue(any(item.label == '疑似重复清单' for item in ui.expander))
            project = library_projects.folder_for(root, pid)
            published, = project.glob("output/*/synthesis.html")
            page = published.read_text(encoding="utf-8")
            self.assertIn("单位待核", page.split("局限与说明", 1)[1])

    def test_selection_published_before_unit_marks_still_verifies(self):
        # A selection published before the marks existed has a report without them.
        earlier_publisher = patch.object(selection, "unit_doubt", return_value=False)
        earlier_publisher.start()
        self.addCleanup(patch.stopall)
        with selected_project() as (ui, root, pid):
            earlier_publisher.stop()
            self.assertFalse(ui.exception)
            report_path, = library_projects.folder_for(root, pid).glob("output/*/report.html")
            self.assertNotIn("单位待核", report_path.read_text(encoding="utf-8"))
            library_transfer.export_package(root)

    def test_new_selection_report_marks_doubted_units_and_verifies(self):
        with selected_project() as (ui, root, pid):
            report_path, = library_projects.folder_for(root, pid).glob("output/*/report.html")
            self.assertIn("单位待核 1 条", report_path.read_text(encoding="utf-8"))
            library_transfer.export_package(root)


if __name__ == "__main__":
    unittest.main()
