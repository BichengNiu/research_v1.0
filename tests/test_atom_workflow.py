from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile
from uuid import uuid4

from research_core import common
from research_core import analyze
from research_core import ingest
from research_core import selection
from research_core import document
from research_app.stages import selection as selection_mod
from research_app.stages.synthesis import collaboration as collaboration_mod
from research_core import retrieve
from research_core import validate
from research_app.stages.extraction import batches as batches_mod, contracts as contracts_mod, passes as passes_mod, protocol as protocol_mod
from research_app import projects as projects_mod
from research_app import jobs as jobs_mod


def stage_fixture(folder, name, uploads, online, *, provider="deepseek", api_key=None,
                  credential_secret=None, ai_settings=None):
    """Prepare a queued intake using the production staging primitive."""
    state = projects_mod.stage_project(folder, name, uploads, online, provider=provider, api_key=api_key,
                              credential_secret=credential_secret, ai_settings=ai_settings)
    projects_mod.save(folder / "state.json", state)
    return folder


def staged_project(label, name, uploads, online, **options):
    return stage_fixture(projects_mod.data_root() / "test-workspaces" / label / uuid4().hex,
                         name, uploads, online, **options)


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
        options["audit"].update(receipt_hash=common.key(["synthetic fixture", result]),
                                result_hash=common.key(result))
    return result


def extract_bundle(document, job, feedback, checkpoint, generate, *, report_label, on_progress):
    """Test helper; exercise the production multi-document dispatcher."""
    result = []
    batches_mod.extract_documents([(document, job, feedback, checkpoint, report_label)], generate,
                      lambda _, stage, **details: on_progress(stage, **details),
                      lambda _, bundle: result.append(bundle))
    return result[0]


class AtomWorkflow(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(collaboration_mod, "run", side_effect=fixture_collaboration))

    def test_forecast_clue_reaches_review_request(self):
        text = '预计 2027 年该行业贡献约 5 个百分点。'
        doc = ingest.parse_document(text.encode('utf-8'), 'sources/report.txt')
        chunk, = doc['chunks']
        cid = chunk['chunk_id']
        raw = dict(chunk_id=cid, quote=text, summary='该行业贡献约 5 个百分点',
                   information_type='事实数据', information_subtype='变化数据', classification_reason='数值',
                   subjects=['行业'], value='5', unit='个百分点', reference_period='2027年',
                   value_literal='5 个百分点', value_start=text.index('5'))
        atom, = passes_mod.attach_candidates([raw], doc, {cid: chunk}, 'Report').values()
        self.assertEqual(atom['information_type'], '事实数据')
        self.assertEqual(validate.atom_issues(doc, atom, chunk, {cid: chunk}), [])
        seen = []

        def generate(_prompt, payload, **_options):
            seen.append(payload)
            raise RuntimeError('request captured offline')

        bundle = dict(atom_version=validate.ATOM_VERSION, parse_checksum='fixture',
                      retrieval_version=retrieve.RETRIEVE_VERSION, review_method='same_context',
                      review_provenance=dict(origin='离线测试', protocol='direct-review'), evidence=[], reviews=[])
        with self.assertRaisesRegex(RuntimeError, 'request captured offline'):
            passes_mod.review_atoms(doc, [chunk], [], {atom['id']: atom}, {cid: '原文'}, bundle, [],
                                   generate, report_label='Report', show_stage=lambda *_a, **_k: None)
        self.assertIn('预计', seen[0]['candidate_issues'][atom['id']][0])

    def test_forecast_prompt_changes_compact_checkpoint_identity(self):
        fields = contracts_mod.COMPACT_ATOM_FIELDS
        self.assertIn('预计/预测/预期/有望/将', fields)
        self.assertIn('expected/forecast/projected/will', fields)
        self.assertIn('preserve the marker and target period in the claim', fields)
        state = dict(provider='deepseek', ai_settings={'model_name': 'offline'}, phase='retrieve_queued')
        current = jobs_mod.job_generator(state, 'offline')
        with patch.object(contracts_mod, 'COMPACT_ATOM_FIELDS', fields + ' previous'):
            previous = jobs_mod.job_generator(state, 'offline')
        job = dict(parse_checksum='fixture')
        self.assertNotEqual(batches_mod.atom_checkpoint(Path('checkpoints'), job, [], current, 'Report'),
                            batches_mod.atom_checkpoint(Path('checkpoints'), job, [], previous, 'Report'))

    def test_unit_unknown_is_allowed_when_original_number_has_no_unit(self):
        for text, literal, kind, allowed in (
            ("GDP | 4.3", "4.3", "table_row", True),
            ("GDP | 4.3%", "4.3%", "table_row", False),
            ("GDP 4.3", "4.3", "paragraph", True),
            ("GDP 4.3%", "4.3", "paragraph", False),
        ):
            with self.subTest(text=text, kind=kind):
                issues = []
                validate.check_numeric(
                    {"value": "4.3", "unit": "unknown", "value_literal": literal,
                     "value_start": text.index(literal), "qualifier": None},
                    text, 0, len(text), issues.append, kind)
                self.assertEqual(not issues, allowed, issues)

    def test_supported_fraction_is_scanned_with_exact_offset_and_audited(self):
        text = "全年均价较上年上涨约三分之一。二十三分之一。"
        chunk = dict(kind="paragraph", text=text)
        offset = text.index("三分之一")
        self.assertEqual(validate.numeric_spans(chunk), [(offset, offset + 4, "三分之一")])
        base = dict(value="1/3", unit="比例", value_literal="三分之一")
        for start, qualifier, expected in ((offset, "约", []),
                                           (text.rindex("三分之一"), None, ["partial numeric token"])):
            with self.subTest(start=start):
                issues = []
                validate.check_numeric(dict(base, value_start=start, qualifier=qualifier),
                                           text, 0, len(text), issues.append, chunk["kind"])
                self.assertEqual(issues, expected)

    def test_numeric_source_offset_cannot_move_to_another_identical_literal(self):
        text = "行业增速为4%。全市增速也为4%。"
        doc = ingest.parse_document(text.encode(), "sources/report.txt")
        chunk, = doc["chunks"]
        cid = chunk["chunk_id"]
        raw = dict(chunk_id=cid, quote="全市增速也为4%。", summary="全市增速为4%。",
                   information_type="事实数据", information_subtype="水平数据", classification_reason="原文数值",
                   subjects=["全市"], value="4", unit="%", reference_period="unknown",
                   value_literal="4%", value_start=text.index("4%"))
        atom, = passes_mod.attach_candidates([raw], doc, {cid: chunk}, "Report").values()
        issues = validate.atom_issues(doc, atom, chunk, {cid: chunk})
        self.assertIn("value span mismatch", issues)

    def test_event_time_is_source_anchored_and_not_inferred(self):
        text = "On 6 December 2026 the ministry announced a policy."
        doc = ingest.parse_document(text.encode(), "sources/report.txt")
        chunk, = doc["chunks"]
        cid = chunk["chunk_id"]
        raw = dict(chunk_id=cid, quote=text, summary="The ministry announced a policy.",
                   information_type="事实事件", information_subtype="行动",
                   classification_reason="announcement", subjects=["ministry"],
                   event_time="6 December 2026")
        atom, = passes_mod.attach_candidates([raw], doc, {cid: chunk}, "Report").values()
        self.assertEqual(atom["event_time"], "6 December 2026")
        self.assertIsNone(atom["reference_period"])
        self.assertIsNone(atom["publication_date"])
        self.assertEqual(validate.atom_issues(doc, atom, chunk, {cid: chunk}), [])
        for invalid in ("2026-12-07", 2026, ""):
            modified = dict(atom, event_time=invalid)
            self.assertTrue(any("event time" in e for e in validate.atom_issues(doc, modified, chunk, {cid: chunk})))
        unknown = dict(raw)
        del unknown["event_time"]
        legacy, = passes_mod.attach_candidates([unknown], doc, {cid: chunk}, "Report").values()
        self.assertNotIn("event_time", legacy)
        self.assertEqual(legacy["id"], atom["id"])

    def test_chart_number_recovers_exact_row_from_selected_occurrence(self):
        row = "| 医疗卫生与社会工作 | +14.3% |"
        text = "| 行业 | 同比变化 |\n" + row
        atom = dict(quote="医疗卫生与社会工作：14.3%", value_literal="+14.3%",
                    value_start=text.index("+14.3%"))
        protocol_mod.anchor_visual_quote(atom, text)
        start, end = validate.locate(text, atom["quote"], atom["quote_start"])
        self.assertEqual(text[start:end], row)
        self.assertEqual(atom["value_start"], text.index("+14.3%"))

        unbound = dict(quote="医疗卫生与社会工作：14.3%", value_literal="-14.3%",
                       value_start=text.index("+14.3%"))
        protocol_mod.anchor_visual_quote(unbound, text)
        self.assertNotIn("quote_start", unbound)

    def test_chart_cell_quote_recovers_only_a_unique_original_row(self):
        row = "| 2026年全年石油GDP增速 | 0.8% | 两位数负增长 |"
        text = "| 指标 | 阿联酋 | 沙特 |\n" + row
        quote = "2026年全年石油GDP增速 | 两位数负增长"
        atom = dict(quote=quote)
        protocol_mod.anchor_visual_quote(atom, text)
        self.assertEqual(atom["quote"], row)
        validate.locate(text, atom["quote"], atom["quote_start"])

        ambiguous = dict(quote=quote)
        protocol_mod.anchor_visual_quote(ambiguous, text + "\n" + row)
        self.assertEqual(ambiguous, {"quote": quote})

    def test_compact_plan_groups_numeric_blocks_within_output_budget(self):
        blocks = [
            ("heading", "背景"),
            ("paragraph", "政策措施已公布。"),
            ("heading", "行业"),
            ("paragraph", "报告预计需求上升。"),
            ("paragraph", "、".join(f"{i}%" for i in range(1, 13))),
            ("heading", "预期"),
            ("paragraph", "预测取决于外部环境。"),
        ]
        chunks = [dict(chunk_id=str(i), location=f"paragraph/{i}", text=text, kind=kind)
                  for i, (kind, text) in enumerate(blocks)]
        plan = list(batches_mod.batch_context(chunks, output_limit=contracts_mod.COMPACT_ATOM_OUTPUT_LIMIT, compact=True))
        self.assertEqual([(start, end) for start, end, _, _ in plan], [(0, 7)])
        limited = list(batches_mod.batch_context(chunks, output_limit=1500, compact=True))
        self.assertGreater(len(limited), 1)
        self.assertEqual([row for _, _, group, _ in limited for row in group], chunks)

    def test_previous_retrieval_plan_is_rejected(self):
        with TemporaryDirectory() as scratch:
            project = Path(scratch)
            (project / "sources").mkdir()
            (project / "sources" / "note.txt").write_text("Oil output increased.", encoding="utf8")
            plan = retrieve.plan(project, "fraction-scan")
        previous = dict(plan, retrieval_version="retrieve-7")
        with self.assertRaises(retrieve.RetrieveRulesChanged):
            retrieve.validate_plan(previous)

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
        batches_mod.retrieve_job(folder, state, generate)
        self.assertEqual(state["catalog_run"], run)
        self.assertEqual(state["phase"], "evidence_review")
        return retrieve.read_publication(folder, run)

    def test_atom_review_adds_missed_evidence_and_repairs_only_invalid_chunk(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Research", [("report.docx", word_document())], False)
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

            _, audit, atoms, _ = self.run_catalog(folder, projects_mod.read_project(folder), "catalog", generation)
            self.assertEqual(repair_targets, ["Oil output | 4%"])
            self.assertEqual([atom["value_literal"] for atom in atoms.values() if atom["value"]], ["4%"])
            self.assertEqual([(atom["value"], atom["unit"]) for atom in atoms.values() if atom["value"]],
                             [("4", "%")])
            self.assertEqual(audit["status"], "provisional")

    def test_unit_bearing_number_cannot_be_excluded_as_context(self):
        # Live run: a reviewer excluded a repeated forecast (100美元) as context_only "covered elsewhere".
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Research", [("report.docx", word_document())], False)
            feedback = []

            def generation(instructions, payload):
                result = self.extraction(instructions, payload)
                if "extraction pass" in instructions:
                    result["evidence"] = [row for row in result["evidence"] if row["value"] is None]
                    return result
                number_index = next(iter(payload["numeric_tokens"]))
                cid = payload["numeric_tokens"][number_index]["chunk_id"]
                if not payload["validation_feedback"]:
                    result["reviews"][cid]["numbers"][number_index] = dict(decision="context_only",
                                                                           reason="Covered by another paragraph.")
                    return result
                feedback.append(json.dumps(payload["validation_feedback"], ensure_ascii=False))
                original = self.extraction("extraction pass", {"target": payload["chunks"], "adjacent": payload["adjacent"]})
                item = original["evidence"][0]
                item.pop("chunk_id")
                item.update(value="4%", unit="百分比")
                result["reviews"][cid]["add"] = [item]
                return result

            _, audit, atoms, _ = self.run_catalog(folder, projects_mod.read_project(folder), "catalog", generation)
            self.assertTrue(feedback and "带计量单位" in feedback[0])
            self.assertEqual([atom["value_literal"] for atom in atoms.values() if atom["value"]], ["4%"])
            self.assertEqual(audit["status"], "provisional")

    def test_two_questions_share_ids_incremental_ingest_and_selection_resumes(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Research", [("report.docx", word_document())], False)
            state = projects_mod.read_project(folder)
            extraction = Mock(side_effect=self.extraction, execution_identity=None)
            plan, audit, atoms, catalog_hash = self.run_catalog(folder, state, "catalog", extraction)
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
                    return {"decisions": dict.fromkeys(payload["first"])}
                return {"decisions": {
                    row["id"]: dict(
                        role="direct" if row["value"] or (second and "tourism" in row["subjects"]) else "exclude",
                        reason="Compared against the question")
                    for row in payload["atoms"]}}

            select = Mock(side_effect=choose, execution_identity=None)
            policy = selection_mod.selection_policy(None)
            def publish(request, model):
                decisions, receipts = selection_mod.review_selection(folder,request,model,atoms,{},policy)
                return selection.publish(folder,request["run"],"catalog",request["objective"],decisions,
                    catalog_hash=catalog_hash,review_receipts=receipts,policy=policy,return_publication=True)
            first = dict(run="oil-selection",objective="Compare oil growth")
            publish(first, select)
            second = dict(run="oil-tourism-selection",objective="Compare growth in oil and tourism")
            final = folder / "output" / second["run"]
            rename = Path.rename

            def interrupt(path, target):
                if target == final:
                    raise OSError("interrupted publication")
                return rename(path, target)

            with patch.object(Path, "rename", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
                publish(second, select)
            self.assertFalse(final.exists())
            publish(second, Mock(side_effect=AssertionError("reselected finished batch"), execution_identity=None))
            _, first_atoms = document.upstream(folder, first["run"])
            snapshot, second_atoms = document.upstream(folder, second["run"])
            self.assertEqual(set(first_atoms), {datum["id"]})
            self.assertEqual(len(second_atoms), 2)
            self.assertEqual(first_atoms[datum["id"]], second_atoms[datum["id"]])
            self.assertEqual(snapshot["retrieval_status"], "provisional")
            analyze.prepare(folder, second["run"], None, "analysis",
                                dict(objective="Tourism", language="en", scope_confirmation="Confirmed"))
            self.assertEqual(extraction.call_count, 2)

            state["sources"].append(dict(source="sources/new.txt", label="New document"))
            (folder / "sources" / "new.txt").write_text("A new oil policy took effect.", encoding="utf-8")
            next_plan, _, next_atoms, _ = self.run_catalog(folder, state, "catalog-later", extraction)
            self.assertEqual({job["source"]: job["action"] for job in next_plan["jobs"]},
                             {"sources/001.docx": "reuse", "sources/new.txt": "scan"})
            self.assertEqual(extraction.call_count, 4)
            self.assertTrue(atoms.keys() < next_atoms.keys())
            self.assertEqual(document.upstream(folder, second["run"])[1], second_atoms)

    def test_incremental_selection_reuses_first_pass_and_reviews_entire_catalog(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Research", [("report.docx", word_document())], False)
            state = projects_mod.read_project(folder)
            _, _, atoms, _ = self.run_catalog(folder, state, "catalog", self.extraction)
            calls = []
            def model(_, payload):
                ids = [row["id"] for row in payload["atoms"]]
                calls.append(("review" if "first" in payload else "first", len(ids)))
                if "first" in payload:
                    return {"decisions": dict.fromkeys(ids)}
                return {"decisions": {i: dict(role="direct", reason="Relevant") for i in ids}}
            policy = selection_mod.selection_policy(None)
            request = dict(run="first-selection",objective="Oil")
            decisions, _ = selection_mod.review_selection(folder,request,model,atoms,{},policy)
            self.assertEqual(calls, [("first", len(atoms)), ("review", len(atoms))])
            state["sources"].append(dict(source="sources/new.txt", label="New document"))
            (folder / "sources" / "new.txt").write_text("A new oil policy took effect.", encoding="utf-8")
            _, _, updated, _ = self.run_catalog(folder, state, "new-catalog", self.extraction)
            calls.clear()
            newer = dict(run="updated-selection",objective="Oil")
            prior = {eid:decisions[eid] for eid,atom in updated.items() if atoms.get(eid)==atom}
            reviewed, receipts = selection_mod.review_selection(folder,newer,model,updated,prior,policy)
            self.assertEqual(calls, [("first", len(updated)-len(atoms)), ("review", len(updated))])
            self.assertEqual(set(selection.selected_atoms(updated,reviewed)), set(updated))
            selection.validate_receipts(receipts,reviewed)
            calls.clear()
            self.assertEqual(selection_mod.review_selection(folder,newer,model,updated,prior,policy),(reviewed,receipts))
            self.assertEqual(calls, [])

    def test_invalid_research_decisions_do_not_publish(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Research", [("report.docx", word_document())], False)
            _, _, atoms, _ = self.run_catalog(folder, projects_mod.read_project(folder), "catalog", self.extraction)
            request = dict(run="invalid-selection",objective="Oil")
            with self.assertRaisesRegex(ValueError, "cover every supplied atom"):
                selection_mod.review_selection(folder,request,Mock(return_value={"decisions": {}}, execution_identity=None),
                                     atoms,{},selection_mod.selection_policy(None))
            self.assertFalse(list((folder/"checkpoints"/request["run"]).rglob("*.json")))

    def test_targeted_correction_reuses_unaffected_blocks(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Research", [("report.docx", word_document())], False)
            state = projects_mod.read_project(folder)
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
            batches_mod.retrieve_job(folder, state, corrected)
            self.assertEqual(calls, [[target["chunk_id"]], [target["chunk_id"]]])
            revised = retrieve.read_publication(folder, "targeted")[2]
            self.assertEqual(len(revised), len(original))
            self.assertEqual({eid: row for eid,row in original.items() if eid != target["id"]},
                             {eid: row for eid,row in revised.items() if eid in original})

    def test_accepted_correction_retains_prior_document_revision(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Research", [("report.docx", word_document())], False)
            state = projects_mod.read_project(folder)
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

            batches_mod.retrieve_job(folder, state, corrected)
            _, corrected_audit, revised, _ = retrieve.read_publication(folder, "correction")
            self.assertEqual(corrected_audit["profiles"][0]["supersedes_record_checksum"], checksum)
            archive = folder / "library" / "atom-revisions" / (checksum.split(":")[1] + ".json")
            self.assertEqual(common.read_record(archive)[1], checksum)
            self.assertEqual(len(original.keys() & revised.keys()), len(original) - 1)
            self.assertEqual(retrieve.read_publication(folder, "catalog")[2], original)
