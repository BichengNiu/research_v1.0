from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from research_app import workflow as app


def word_document():
    def paragraph(text):
        return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"

    def table_row(*values):
        return "<w:tr>" + "".join(f"<w:tc>{paragraph(value)}</w:tc>" for value in values) + "</w:tr>"

    raw = BytesIO()
    with ZipFile(raw, "w") as archive:
        archive.writestr("word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            + paragraph("The UAE reported higher oil output.")
            + paragraph("The authors expect tourism demand to improve.")
            + paragraph("The authors attribute the higher output to relaxed quotas.")
            + "<w:tbl>" + table_row("Indicator", "Year-over-year change")
            + table_row("Oil output", "4%") + "</w:tbl>"
            + paragraph("Note: Growth excludes condensate.")
            + "</w:body></w:document>")
    return raw.getvalue()


def fixture_collaboration(generate, prompt, data, **options):
    result = generate(prompt, data)
    if options.get("audit") is not None:
        options["audit"].update(receipt_hash=app.common.key(["synthetic fixture", result]),
                                result_hash=app.common.key(result))
    return result


def extract_bundle(document, job, feedback, checkpoint, generate, *, report_label, on_progress):
    """Test helper; exercise the production multi-document dispatcher."""
    result = []
    app.extract_documents([(document, job, feedback, checkpoint, report_label)], generate,
                      lambda _, stage, **details: on_progress(stage, **details),
                      lambda _, bundle: result.append(bundle))
    return result[0]


class AtomWorkflow(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(app.collaboration, "run", side_effect=fixture_collaboration))

    def test_unit_unknown_is_allowed_when_original_number_has_no_unit(self):
        for text, literal, kind, allowed in (
            ("GDP | 4.3", "4.3", "table_row", True),
            ("GDP | 4.3%", "4.3%", "table_row", False),
            ("GDP 4.3", "4.3", "paragraph", True),
            ("GDP 4.3%", "4.3", "paragraph", False),
        ):
            with self.subTest(text=text, kind=kind):
                issues = []
                app.validate.check_numeric(
                    {"value": "4.3", "unit": "unknown", "value_literal": literal,
                     "value_start": text.index(literal), "qualifier": None},
                    text, 0, len(text), issues.append, kind)
                self.assertEqual(not issues, allowed, issues)

    def extraction(self, instructions, payload):
        self.assertNotIn("topic", payload)
        if "extraction pass" not in instructions:
            return {"reviews": {chunk["chunk_id"]: dict(
                reason="Compared the candidate with the source", reject={}, add=[], numbers={})
                for chunk in payload["chunks"]}}

        atoms = []
        blocks = {chunk["text"]: chunk for chunk in payload["target"] + payload["adjacent"]}
        for chunk in payload["target"]:
            quote = chunk["text"]
            if quote.startswith(("Indicator", "Note:")):
                continue
            primary, subtype = "事实事件", "客观状态"
            attrs = {}
            if quote.endswith("4%"):
                primary, subtype = "事实数据", "变化数据"
                attrs = dict(value="4", value_literal="4%", unit="%", basis="Year over year; excludes condensate",
                             relation_anchors=[dict(chunk_id=blocks[text]["chunk_id"], quote=text, quote_start=0)
                                               for text in ("Indicator | Year-over-year change",
                                                            "Note: Growth excludes condensate.")])
            elif "tourism" in quote:
                primary, subtype = "观点判断", "趋势判断"
                attrs = dict(attribution="The authors", subjects=["tourism"])
            elif "quotas" in quote:
                primary, subtype = "分析解释", "原因解释"
                attrs = dict(attribution="The authors", subjects=["oil", "quotas"])
            atom = dict(chunk_id=chunk["chunk_id"], quote=quote, quote_start=0, summary=quote,
                        subjects=["oil"], geography="UAE", indicator="output", reference_period="unknown",
                        value=None, unit=None, qualifier=None, basis=None, publication_date=None,
                        original_institution=None, information_type=primary, information_subtype=subtype,
                        classification_reason="Matches source wording", attribute_tags=[], relation_anchors=[])
            atoms.append(dict(atom, **attrs))
        return {"evidence": atoms, "reasons": {chunk["chunk_id"]: "Reviewed" for chunk in payload["target"]}}

    def run_catalog(self, folder, state, run, generate):
        state.update(retrieve_run=run, feedback=[], correct=[])
        app.retrieve_job(folder, state, generate)
        self.assertEqual(state["catalog_run"], run)
        self.assertEqual(state["phase"], "evidence_review")
        return app.retrieve.read_publication(folder, run)

    def test_atom_review_adds_missed_evidence_and_repairs_only_invalid_chunk(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = app.create("alice", "Research", [("report.docx", word_document())], False)
            repair_targets = []

            def generation(instructions, payload):
                if "extraction pass" in instructions:
                    result = self.extraction(instructions, payload)
                    result["evidence"] = [row for row in result["evidence"] if row["value"] is None]
                    return result
                result = self.extraction(instructions, payload)
                if not payload["validation_feedback"]:
                    return result
                repair_targets.extend(row["text"] for row in payload["chunks"])
                original = self.extraction("extraction pass",
                                           {"target": payload["chunks"], "adjacent": payload["adjacent"]})
                item = original["evidence"][0]
                cid = item.pop("chunk_id")
                item.update(value="4%", unit="百分比")
                result["reviews"][cid]["add"] = [item]
                # Host recomputes coverage after the added atom anchors this number.
                number_index = next(iter(payload["numeric_tokens"]))
                result["reviews"][cid]["numbers"][number_index] = dict(decision="context_only", reason="Duplicate.")
                return result

            _, audit, atoms, _ = self.run_catalog(folder, app.read_project(folder), "catalog", generation)
            self.assertEqual(repair_targets, ["Oil output | 4%"])
            self.assertEqual([atom["value_literal"] for atom in atoms.values() if atom["value"]], ["4%"])
            self.assertEqual([(atom["value"], atom["unit"]) for atom in atoms.values() if atom["value"]],
                             [("4", "%")])
            self.assertEqual(audit["status"], "provisional")

    def test_two_questions_share_ids_incremental_ingest_and_selection_resumes(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = app.create("alice", "Research", [("report.docx", word_document())], False)
            state = app.read_project(folder)
            extraction = Mock(side_effect=self.extraction, execution_identity=None)
            plan, audit, atoms, _ = self.run_catalog(folder, state, "catalog", extraction)
            self.assertNotIn("topics", plan)
            self.assertEqual((audit["metrics"]["submitted"], extraction.call_count, len(atoms)), (1, 2, 4))
            self.assertFalse((folder / "library" / "topics.json").exists())
            self.assertTrue(all("relevance" not in atom for atom in atoms.values()))
            datum = next(atom for atom in atoms.values() if atom["value"])
            self.assertEqual(datum["value_literal"], "4%")
            self.assertEqual(len(datum["relation_anchors"]), 2)

            def choose(_, payload):
                second = "tourism" in payload["objective"]
                if "first" in payload:
                    return {"reviewed_ids": list(payload["first"]), "changes": {}}
                return {"decisions": {
                    row["id"]: dict(
                        role="direct" if row["value"] or (second and "tourism" in row["subjects"]) else "exclude",
                        reason="Compared against the question")
                    for row in payload["atoms"]}}

            select = Mock(side_effect=choose, execution_identity=None)
            first = app.new_selection(folder, "catalog", "Compare oil growth")
            app.prepare_selection(folder, first, select)
            second = app.new_selection(folder, "catalog", "Compare growth in oil and tourism")
            final = folder / "output" / second["run"]
            rename = Path.rename

            def interrupt(path, target):
                if target == final:
                    raise OSError("interrupted publication")
                return rename(path, target)

            with patch.object(Path, "rename", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
                app.prepare_selection(folder, second, select)
            self.assertFalse(final.exists())
            app.prepare_selection(folder, second, Mock(side_effect=AssertionError("reselected finished batch"), execution_identity=None))
            _, first_atoms = app.synthesize.upstream(folder, first["run"])
            snapshot, second_atoms = app.synthesize.upstream(folder, second["run"])
            self.assertEqual(set(first_atoms), {datum["id"]})
            self.assertEqual(len(second_atoms), 2)
            self.assertEqual(first_atoms[datum["id"]], second_atoms[datum["id"]])
            self.assertEqual(snapshot["retrieval_status"], "provisional")
            app.analyze.prepare(folder, second["run"], None, "analysis",
                                dict(objective="Tourism", language="en", scope_confirmation="Confirmed"))
            self.assertEqual(extraction.call_count, 2)

            state["sources"].append(dict(source="sources/new.txt", label="New document"))
            (folder / "sources" / "new.txt").write_text("A new oil policy took effect.", encoding="utf-8")
            next_plan, _, next_atoms, _ = self.run_catalog(folder, state, "catalog-later", extraction)
            self.assertEqual({job["source"]: job["action"] for job in next_plan["jobs"]},
                             {"sources/001.docx": "reuse", "sources/new.txt": "scan"})
            self.assertEqual(extraction.call_count, 4)
            self.assertTrue(atoms.keys() < next_atoms.keys())
            self.assertEqual(app.synthesize.upstream(folder, second["run"])[1], second_atoms)

    def test_invalid_research_decisions_do_not_publish(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = app.create("alice", "Research", [("report.docx", word_document())], False)
            self.run_catalog(folder, app.read_project(folder), "catalog", self.extraction)
            request = app.new_selection(folder, "catalog", "Oil")
            with self.assertRaisesRegex(ValueError, "cover every supplied atom"):
                app.prepare_selection(folder, request, Mock(return_value={"decisions": {}}, execution_identity=None))
            self.assertFalse((folder / "output" / request["run"]).exists())

    def test_targeted_correction_reuses_unaffected_blocks(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = app.create("alice", "Research", [("report.docx", word_document())], False)
            state = app.read_project(folder)
            plan, _, original, _ = self.run_catalog(folder, state, "original", self.extraction)
            target = next(row for row in original.values() if "tourism" in row["quote"])
            state.update(retrieve_run="targeted", correct=[plan["jobs"][0]["key"]],
                         feedback=[dict(source=target["source"], evidence=target["id"], note="Refine summary")])
            calls = []
            def corrected(prompt, payload):
                calls.append([row["chunk_id"] for row in payload.get("target", payload.get("chunks", []))])
                result = self.extraction(prompt, payload)
                for item in result.get("evidence", []):
                    item["summary"] = "Tourism demand is expected to improve."
                return result
            app.retrieve_job(folder, state, corrected)
            self.assertEqual(calls, [[target["chunk_id"]], [target["chunk_id"]]])
            revised = app.retrieve.read_publication(folder, "targeted")[2]
            self.assertEqual(len(revised), len(original))
            self.assertEqual({eid: row for eid,row in original.items() if eid != target["id"]},
                             {eid: row for eid,row in revised.items() if eid in original})

    def test_accepted_correction_retains_prior_document_revision(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = app.create("alice", "Research", [("report.docx", word_document())], False)
            state = app.read_project(folder)
            plan, audit, original, _ = self.run_catalog(folder, state, "catalog", self.extraction)
            job = plan["jobs"][0]
            checksum = audit["profiles"][0]["record_checksum"]
            state.update(retrieve_run="correction", correct=[job["key"]])

            def corrected(instructions, payload):
                response = self.extraction(instructions, payload)
                for atom in response.get("evidence", []):
                    if atom["value"] == "4":
                        atom["summary"] = "The table reports a 4% increase in oil output."
                return response

            app.retrieve_job(folder, state, corrected)
            _, corrected_audit, revised, _ = app.retrieve.read_publication(folder, "correction")
            self.assertEqual(corrected_audit["profiles"][0]["supersedes_record_checksum"], checksum)
            archive = folder / "library" / "atom-revisions" / (checksum.split(":")[1] + ".json")
            self.assertEqual(app.common.read_record(archive)[1], checksum)
            self.assertEqual(len(original.keys() & revised.keys()), len(original) - 1)
            self.assertEqual(app.retrieve.read_publication(folder, "catalog")[2], original)
