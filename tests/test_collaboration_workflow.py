"""Real orchestration and existing stage validators with scripted model responses."""
import contextlib
import json
import os
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from collections import Counter

from research_app import jobs as jobs_mod
from research_core import common
from research_app import host
from research_core import analyze
from research_core import ingest
from research_core import selection
from research_core import document
from research_app.stages import analysis as analysis_mod
from research_app.stages import selection as selection_mod
from research_app.stages.synthesis import context as context_mod
from research_app.stages.synthesis import contracts as synthesis_contracts_mod
from research_app.stages.synthesis import draft as draft_mod
from research_app.stages.synthesis import pipeline as pipeline_mod
from research_app.stages.synthesis import plan as plan_mod
from research_app.stages.synthesis import repair as repair_mod
from research_app.stages.synthesis import review as review_mod
from research_app.stages.synthesis import wire as wire_mod
from research_app.stages.synthesis import collaboration as collaboration_mod
from research_core import retrieve
from research_app.stages.extraction import batches as batches_mod, contracts as contracts_mod, passes as passes_mod
from research_app import calls as calls_mod, intake as intake_mod, projects as projects_mod, references as references_mod
import test_atom_workflow as atoms_fixture
import test_synthesize as synthesis_fixture
import test_analyze as analysis_fixture



def outline_context(evidence, payload, generate):
    return context_mod.SynthesisContext(task=payload["task"], evidence=evidence, books={}, instructions="",
                                        payload=payload, generate=generate, root=Path("."))


class CollaborationWorkflow(unittest.TestCase):
    def test_successful_model_response_is_cached_before_validation_and_reused(self):
        with TemporaryDirectory() as temp:
            progress = jobs_mod.JobProgress()
            progress.response_dir = Path(temp) / "responses"
            progress.response_namespace = "test-namespace"
            calls = []
            def transport(instructions, payload):
                calls.append(instructions)
                return {"draft": "ok"}
            generate = progress.counted(transport, phase="synthesis_queued")
            first = generate("Synthesize all evidence under this task.", {"evidence": {}})
            second = generate("Synthesize all evidence under this task.", {"evidence": {}})
            self.assertEqual((first, second), ({"draft": "ok"}, {"draft": "ok"}))
            self.assertEqual(calls, ["Synthesize all evidence under this task."])
            self.assertEqual(progress.reused, 1)
            # An invalid response is not a paid success and must be requested again next time.
            def invalid(instructions, payload):
                raise host.InvalidModelOutput("bad JSON")
            failing = progress.counted(invalid, phase="synthesis_queued")
            with self.assertRaises(host.InvalidModelOutput):
                failing("Synthesize all evidence under this task.", {"evidence": {"other": {}}})
            self.assertEqual(len(list((Path(temp) / "responses").glob("*.json"))), 1)

    def test_metadata_catalog_selection_and_cache_reuse(self):
        seen = []
        fixture = atoms_fixture.AtomWorkflow()
        def model(prompt, data):
            if "bibliographic" in prompt:
                return {"fields": {}}
            if "Select evidence" in prompt:
                seen.append("selection")
                if "first" in data:
                    return {"decisions": dict.fromkeys(data["first"]) | {
                        data["atoms"][0]["id"]: {"role": "direct", "reason": "Relevant to the question"}}}
                return {"decisions": {row["id"]: {"role": "exclude", "reason": "Initial draft"}
                                      for row in data["atoms"]}}
            self.assertTrue("extraction pass" in prompt or "Review each source chunk" in prompt)
            return fixture.extraction(prompt, data)

        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = projects_mod.read_project(folder)
            intake_mod.bibliography(folder, state, model)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            batches_mod.retrieve_job(folder, state, model)
            self.assertEqual(state["phase"], "evidence_review")
            _, catalog_audit, atoms, catalog_hash = retrieve.read_publication(folder, "catalog")
            self.assertEqual(len(atoms), 4)
            atom_receipts = catalog_audit["profiles"][0]["coverage"]["review_receipts"]
            self.assertTrue(atom_receipts)
            self.assertTrue(all(len(receipt) == 64 for receipt in atom_receipts.values()))
            self.assertFalse((folder / "checkpoints" / "catalog").exists())
            request = dict(run="selection",objective="Compare oil growth")
            policy = selection_mod.selection_policy(None)
            decisions, reviewed = selection_mod.review_selection(folder,request,model,atoms,{},policy)
            selection.publish(folder,request["run"],"catalog",request["objective"],decisions,
                                  catalog_hash=catalog_hash,review_receipts=reviewed,policy=policy)
            _, evidence = document.upstream(folder, request["run"])
            self.assertEqual(len(evidence), 1)
            plan, _, _, _ = retrieve.read_publication(folder, request["run"])
            receipts = plan["selection"]["review_receipts"]
            selection.validate_receipts(receipts, plan["selection"]["decisions"])
            self.assertEqual(set(receipts[0]["ids"]), set(atoms))
            changed = dict(plan["selection"]["decisions"])
            eid = receipts[0]["ids"][0]
            changed[eid] = dict(changed[eid], reason="tampered")
            with self.assertRaisesRegex(ValueError, "differ from reviewed result"):
                selection.validate_receipts(receipts, changed)
            self.assertEqual(Counter(seen), {"selection": 2})
            self.assertEqual(selection_mod.review_selection(folder,request,lambda *_: self.fail("Selection should be reused"),
                                 atoms,{},policy),(decisions,reviewed))
            state.update(retrieve_run="catalog-next")
            batches_mod.retrieve_job(folder, state, lambda *_: self.fail("Accepted atoms should be reused"))

    def test_synthesis_dialogue_and_analysis_reviewed_before_publication(self):
        stages = []
        dialogue_drafts = []
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = document.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books)
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    if data["stage"] in {"analysis-dialogue", "analysis"}:
                        self.assertIn("direction is not an additional assumption", prompt)
                        self.assertIn("Frozen evidence and input assessments are read-only", prompt)
                    if data["stage"] == "analysis-dialogue":
                        self.assertIn("research planning, not a finished analytical report", prompt)
                    stages.append(data["stage"])
                    return {"issues": []}
                if "Synthesize all evidence" in prompt:
                    candidate, markdown = synthesis_fixture.candidate(evidence)
                    return synthesis_fixture.model_draft(candidate, markdown)
                if "Only return an object with directions" in prompt:
                    direction = dict(question="为何增长？", value="解释", hypothesis="候选机制", method="ACH",
                                     gap="缺实际数据", limitation="合成资料", evidence_ids=[next(iter(evidence))])
                    dialogue_drafts.append(data.get("validation_feedback"))
                    if len(dialogue_drafts) == 1:
                        direction.pop("evidence_ids")
                    return dict(directions=[direction], recommendation="建议研究机制",
                                proposal=analysis_fixture.CONTRACT, next_question=None, gaps=["缺统计"])
                return analysis_fixture.valid_candidate(evidence)
            pipeline_mod.synthesis_job(folder, state, synthesis_fixture.section_model(model))
            self.assertEqual(state["phase"], "draft_review")
            state.update(history=[])
            pipeline_mod.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")
            state = dict(analysis_run="a", analysis_request=dict(retrieve_run="r", synthesis_run=None,
                         task=analysis_fixture.TASK_A), analysis_revision=0)
            analysis_mod.analysis_dialogue_job(folder, state, model)
            self.assertEqual(state["phase"], "analysis_review")
            analysis_mod.analysis_execute_job(folder, state, model)
            self.assertEqual(state["phase"], "analysis_published")
            self.assertEqual(analyze.verify(folder, "a")["status"], "provisional")
            self.assertEqual(Counter(stages), {"synthesis": 2, "analysis-dialogue": 2, "analysis": 2})
            self.assertEqual(len(dialogue_drafts), 2)
            self.assertIn("evidence_ids", dialogue_drafts[1])

    def test_invalid_metadata_prevents_initialization(self):
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.txt", b"Report")], False)
            with patch.object(host, "model", return_value={"invalid": []}):
                jobs_mod.work_once(folder, "test-key")
            state = projects_mod.read_project(folder)
            self.assertEqual(state["phase"], "blocked")
            self.assertFalse(state["books"])

    def test_atom_review_adds_omitted_claim_without_reextracting(self):
        fixture = atoms_fixture.AtomWorkflow()
        omitted = "The UAE reported higher oil output."
        calls = []
        def model(prompt, data):
            result = fixture.extraction(prompt, data)
            if "extraction pass" in prompt:
                calls.append("extract")
                result["evidence"] = [row for row in result["evidence"] if row["quote"] != omitted]
            else:
                item = next(row for row in fixture.extraction("extraction pass",
                    {"target": data["chunks"], "adjacent": data["adjacent"]})["evidence"] if row["quote"] == omitted)
                cid = item.pop("chunk_id")
                result["reviews"][cid]["add"] = [item]
            return result
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = projects_mod.read_project(folder)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            batches_mod.retrieve_job(folder, state, model)
            _, audit, evidence, _ = retrieve.read_publication(folder, "catalog")
            self.assertEqual(len(evidence), 4)
            self.assertIn(omitted, {row["quote"] for row in evidence.values()})
            self.assertEqual(calls, ["extract"])
            self.assertEqual(audit["status"], "provisional")

    def test_review_missing_a_block_gets_actionable_feedback(self):
        fixture = atoms_fixture.AtomWorkflow()
        feedback = []
        def model(prompt, payload):
            result = fixture.extraction(prompt, payload)
            if "extraction pass" not in prompt:
                if payload["validation_feedback"]:
                    feedback.extend(payload["validation_feedback"].values())
                elif not feedback:
                    result["reviews"].pop(payload["chunks"][0]["chunk_id"])
                    feedback.append(None)
            return result
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = projects_mod.read_project(folder)
            state.update(retrieve_run="missing", feedback=[], correct=[])
            batches_mod.retrieve_job(folder, state, model)
            self.assertEqual(len(retrieve.read_publication(folder, "missing")[2]), 4)
        self.assertEqual(feedback[1:], ["no review was returned for this block; return exactly one review per target block"])

    def test_failed_review_retries_only_unaccepted_blocks(self):
        fixture = atoms_fixture.AtomWorkflow()
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = projects_mod.read_project(folder)
            state.update(retrieve_run="retry", feedback=[], correct=[])
            failed = []
            def bad(prompt, payload):
                result = fixture.extraction(prompt, payload)
                if "extraction pass" not in prompt:
                    cid = payload["chunks"][0]["chunk_id"]
                    failed.append(cid)
                    result["reviews"][cid]["reason"] = ""
                return result
            with self.assertRaisesRegex(ValueError, "待解决原文块"):
                batches_mod.retrieve_job(folder, state, bad)
            self.assertEqual(len(failed), 3)
            self.assertEqual(len(set(failed)), 1)
            calls = []
            def repaired(prompt, payload):
                self.assertNotIn("extraction pass", prompt)
                calls.append([row["chunk_id"] for row in payload["chunks"]])
                return fixture.extraction(prompt, payload)
            batches_mod.retrieve_job(folder, state, repaired)
            self.assertEqual(calls, [[failed[0]]])
            self.assertEqual(len(retrieve.read_publication(folder, "retry")[2]), 4)

    def test_atom_review_unresolved_note_is_disclosed_without_retry(self):
        fixture = atoms_fixture.AtomWorkflow()
        flagged, feedback = [], []
        def model(prompt, data):
            result = fixture.extraction(prompt, data)
            if "extraction pass" not in prompt:
                feedback.extend(data["validation_feedback"].values())
                if not flagged:
                    flagged.append(data["chunks"][0]["chunk_id"])
                    result["reviews"][flagged[0]]["unresolved"] = ["Check attribution"]
            return result
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = projects_mod.read_project(folder)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            batches_mod.retrieve_job(folder, state, model)
            _, audit, evidence, _ = retrieve.read_publication(folder, "catalog")
            self.assertEqual(len(evidence), 4)
            self.assertEqual(feedback, [])
            self.assertEqual(audit["status"], "provisional")
            notes = [note for profile in audit["profiles"] for note in profile["coverage"].get("unresolved", [])]
            self.assertEqual(notes, [dict(chunk_id=flagged[0], reason="Check attribution")])

    def test_compilation_reports_are_separate_references(self):
        source = "sources/compilation.docx"
        rows = {
            "W": dict(id="W", source=source, original_institution="世界银行", publication_date="2026年10月",
                      report_title="宏观经济与贫困展望"),
            "M": dict(id="M", source=source, original_institution="摩根大通", attribution="ISPI",
                      publication_date="2026-09", report_title="海湾经济观察"),
            "P": dict(id="P", source=source, original_institution="惠誉评级"),
        }
        book = {"fields": {"title": {"value": "阿联酋经济材料", "source": "用户确认"}}}
        refs = references_mod.reference_rows({"units": [{"evidence_ids": list(rows)}]}, rows, {source: book})
        by_ids = {tuple(r["evidence_ids"]): r for r in refs}
        self.assertEqual(set(by_ids), {("W",), ("M",), ("P",)})
        self.assertEqual((by_ids[("W",)]["author"], by_ids[("W",)]["title"], by_ids[("W",)]["date"]),
                         ("世界银行", "宏观经济与贫困展望", "2026-10"))
        self.assertEqual(by_ids[("M",)]["author"], "ISPI")
        self.assertEqual((by_ids[("P",)]["title"], by_ids[("P",)]["date"]), ("阿联酋经济材料", None))
        # A titled section of a standalone upload matching its confirmed metadata stays in the upload's entry.
        standalone = {"fields": {"author": {"value": "世界银行", "source": "用户确认"},
                                 "title": {"value": "《宏观经济与贫困展望》", "source": "用户确认"},
                                 "date": {"value": "2026-10", "source": "用户确认"}}}
        rows = {eid: rows[eid] for eid in ("W", "P")}
        reference, = references_mod.reference_rows({"units": [{"evidence_ids": list(rows)}]}, rows, {source: standalone})
        self.assertEqual(sorted(reference["evidence_ids"]), ["P", "W"])
        # Dates agreeing at their shared precision identify the same work.
        rows["W"] = dict(rows["W"], publication_date="2026-10-15")
        reference, = references_mod.reference_rows({"units": [{"evidence_ids": list(rows)}]}, rows, {source: standalone})
        self.assertEqual(reference["date"], "2026-10")
        rows["W"] = dict(rows["W"], publication_date="2026-09")
        self.assertEqual(len(references_mod.reference_rows({"units": [{"evidence_ids": list(rows)}]}, rows, {source: standalone})), 2)
        # Releases of a recurring report keep their own entries under a year-only upload.
        yearly = deepcopy(standalone)
        yearly["fields"]["date"]["value"] = "2026"
        editions = {"O": dict(rows["W"], id="O", publication_date="2026-10"),
                    "N": dict(rows["W"], id="N", publication_date="2026-11"), "P": rows["P"]}
        refs = references_mod.reference_rows({"units": [{"evidence_ids": list(editions)}]}, editions, {source: yearly})
        self.assertEqual(sorted((r["date"], tuple(r["evidence_ids"])) for r in refs),
                         [("2026", ("P",)), ("2026-10", ("O",)), ("2026-11", ("N",))])
        # Two uploads quoting the same dated report share one entry; each atom keeps its own source.
        other = "sources/another.docx"
        quoted = {"W": rows["W"] | {"publication_date": "2026-10"},
                  "X": dict(rows["W"], id="X", source=other, publication_date="2026-10")}
        books = {source: book, other: {"fields": {"title": {"value": "另一份汇编", "source": "用户确认"}}}}
        reference, = references_mod.reference_rows({"units": [{"evidence_ids": list(quoted)}]}, quoted, books)
        self.assertEqual((reference["evidence_ids"], reference["title"]), (["W", "X"], "宏观经济与贫困展望"))
        self.assertEqual(reference["provenance"].count("汇编内报告"), 1)

    def test_initialization_defers_parse_until_retrieve(self):
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.txt", b"Report")], False)
            state = projects_mod.read_project(folder)
            with patch.object(ingest, "parse_document", side_effect=AssertionError("Premature parse")):
                intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            self.assertEqual(retrieve.plan(folder, "first")["metrics"]["parsed"], 1)
            with patch.object(ingest, "parse_document", side_effect=AssertionError("Unexpected reparse")):
                self.assertEqual(retrieve.plan(folder, "cached")["metrics"]["parse_reused"], 1)

    def test_clean_batch_needs_only_extraction_and_direct_review(self):
        fixture = atoms_fixture.AtomWorkflow()
        calls = []
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.txt", b"Oil output increased.")], False)
            state = projects_mod.read_project(folder)
            def model(prompt, data):
                calls.append(prompt)
                self.assertFalse(prompt.startswith("COLLABORATION"))
                if "extraction pass" not in prompt:
                    self.assertIn("first", data)
                return fixture.extraction(prompt, data)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            batches_mod.retrieve_job(folder, state, model)
            self.assertEqual(len(calls), 2)
            self.assertEqual(sum("extraction pass" in p for p in calls), 1)
            self.assertFalse(list((folder / "checkpoints" / "catalog").rglob("draft.json")))

    def test_unmapped_numbers_are_listed_if_direct_review_misses_them(self):
        fixture = atoms_fixture.AtomWorkflow()
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.txt", b"Oil output increased 4%.")], False)
            state = projects_mod.read_project(folder)
            def model(prompt, data):
                if "extraction pass" in prompt:
                    return {"evidence": [], "reasons": {row["chunk_id"]: "No claim extracted" for row in data["target"]}}
                self.assertTrue(data["numeric_tokens"])
                return fixture.extraction(prompt, data)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            batches_mod.retrieve_job(folder, state, model)
            _, audit, atoms, _ = retrieve.read_publication(folder, "catalog")
            self.assertEqual(atoms, {})
            notes = [row["reason"] for p in audit["profiles"] for row in p["coverage"]["unresolved"]]
            self.assertTrue(any("原文数字「4%」未提取" in note for note in notes), notes)

    def test_synthesis_audit_records_actual_call_counts_by_category(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = document.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            def model(prompt, data, **options):
                return {"issues": []} if prompt.startswith("COLLABORATION independent") else draft
            progress = jobs_mod.JobProgress()
            generate = progress.counted(synthesis_fixture.section_model(model), phase="synthesis_queued")
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            pipeline_mod.synthesis_job(folder, state, generate)
            document.finish(folder, "s")
            audit = common.unseal(projects_mod.read(folder / "output/s/synthesis.json"))["audit"]
            self.assertEqual(audit["model_calls"], 7)
            self.assertEqual(audit["model_call_counts"],
                             {"outline": 1, "draft": 1, "review": 2, "global_audit": 1,
                              "limitations": 1, "abstract": 1})
            self.assertEqual(audit["reused_steps"], 0)

    def test_duplicate_important_evidence_is_normalized_before_validation(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = document.upstream(folder, "r")
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            first = next(iter(evidence))
            unknown = "E" + "a" * 24
            draft["important_evidence"] = [first, first, unknown, *draft["important_evidence"]]
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            _, _, _, importance, _ = draft_mod.validate_draft(
                draft, evidence, synthesis_fixture.TASK, books)
            self.assertEqual(len(importance), len(set(importance)))
            self.assertIn(first, importance)
            self.assertNotIn(unknown, importance)

    def test_targeted_repair_inserts_several_added_blocks_at_their_stated_positions(self):
        para = lambda text: {"kind": "paragraph", "claims": [{"text": text, "evidence_ids": []}]}
        draft = {"blocks": [para("甲"), para("乙")]}
        defect = draft_mod.SynthesisDefect("fix", missing=["E1"])
        response = {"additions": [{"after": 1, "block": para("丙")}, {"after": 0, "block": para("丁")},
                                  {"after": 0, "block": para("戊")}]}
        with TemporaryDirectory() as temp:
            repaired = repair_mod.targeted_repair(lambda prompt, payload: response, Path(temp), draft, defect,
                                           {"E1": dict(summary="补充")},
                                           synthesis_fixture.TASK, section_title="测试", attempt=0)
        self.assertEqual([block["claims"][0]["text"] for block in repaired["blocks"]],
                         ["甲", "丁", "戊", "乙", "丙"])

    def test_repeated_or_empty_limitations_are_normalized_and_a_non_list_is_a_located_defect(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = document.upstream(folder, "r")
            candidate, markdown = synthesis_fixture.candidate(evidence)
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            draft = synthesis_fixture.model_draft(candidate, markdown)
            draft["limitations"] = ["资料范围有限", "资料范围有限", ""]
            *_, limitations = draft_mod.validate_draft(draft, evidence, synthesis_fixture.TASK, books)
            self.assertEqual(limitations.count("资料范围有限"), 1)
            self.assertNotIn("", limitations)
            draft["limitations"] = "资料范围有限"
            with self.assertRaises(draft_mod.SynthesisDefect):
                draft_mod.validate_draft(draft, evidence, synthesis_fixture.TASK, books)

    def test_stored_draft_regenerates_with_feedback_when_limitations_is_not_a_list(self):
        replies = [{"blocks": [], "limitations": "不是列表"}, {"blocks": [], "limitations": []}]
        feedback = []

        def generate(prompt, payload):
            feedback.append(payload["validation_feedback"])
            return replies.pop(0)

        with TemporaryDirectory() as temp:
            response = draft_mod.stored_draft(generate, Path(temp), "x", {}, {"blocks": "list"})
        self.assertEqual(response["limitations"], [])
        self.assertIn("limitations must be a list", feedback[1])

    def test_heading_without_content_is_located_to_its_heading_block(self):
        draft = {"blocks": [{"kind": "heading", "level": 2, "text": "石油增产"}]}
        defect = draft_mod.locate_defect(ValueError("heading without content: 一、石油增产"),
                                   draft, synthesis_fixture.TASK)
        self.assertEqual(set(defect.blocks), {0})

    def test_targeted_repair_supplies_evidence_that_contains_the_missing_number(self):
        evidence = {
            "E1": dict(id="E1", quote="非石油经济增长4.7%。", summary="增长4.7%", source="a.docx"),
            "E2": dict(id="E2", quote="实际GDP增长5.0%。", summary="增长5.0%", source="a.docx"),
        }
        support = repair_mod.repair_support(
            evidence, ["S001: unsupported numbers in cited sentence: 4.7"], {"E2"})
        self.assertEqual(set(support), {"E1"})
        self.assertEqual(repair_mod.repair_support(
            evidence, ["S001: unsupported numbers in cited sentence: 9.9"], {"E1", "E2"}), {})

    def test_paragraph_context_joins_same_paragraph_quotes_in_source_order(self):
        row = dict(source="s.docx", location="body/74")
        first = "IMF预计，阿联酋经济将在2026年收缩3.9%后，于2027年恢复7.7%的增长。"
        evidence = {
            "a": dict(row, quote="其预测建立在霍尔木兹海峡2027年3月开始恢复通航的假设之上。", quote_start=len(first)),
            "b": dict(row, quote=first, quote_start=0),
            "c": dict(row, quote="IMF预计，阿联酋经济将在2026年收缩3.9%后", quote_start=0),
            "d": dict(row, quote="随着能源价格回落", quote_start=200),
            "e": dict(source="s.docx", location="body/75", quote="单独一句。", quote_start=0)}
        context = context_mod.source_paragraphs(evidence)
        self.assertEqual(context, {"s.docx#body/74": evidence["b"]["quote"] + evidence["a"]["quote"]
                                   + "……" + evidence["d"]["quote"]})
        self.assertEqual(context_mod.source_paragraphs(evidence, {"s.docx#body/75"}), {})

    def test_paragraph_context_reads_table_row_with_its_header_anchor(self):
        header = "| 行业 | 实际增速 | 名义增速 | 实际增加值 | GDP占比 |"
        row = "| 房地产业 | -2.5% | 5.4% | 558 | 11.8% |"
        atom = dict(source="s.docx", location="image 1/chars 1-231", chunk_id="CH1", quote=row,
                    quote_start=len(header) + 1, relation_anchors=[
                        dict(chunk_id="CH1", quote=header, quote_start=0),
                        dict(chunk_id="CH0", quote="迪拜统计局：2026年上半年", quote_start=0)])
        # Only the same-chunk header joins the paragraph; another chunk's heading anchor does not.
        self.assertEqual(context_mod.source_paragraphs({"a": atom}), {"s.docx#image 1/chars 1-231": header + "……" + row})
        self.assertEqual(context_mod.synthesis_evidence_view(atom)["relation_anchors"], atom["relation_anchors"])

    def test_stale_limitations_are_removed_against_final_body(self):
        limitations = ["材料未覆盖财政赤字与政府债务。", "迪拜数据不能等同于全国。"]
        def model(prompt, data):
            self.assertTrue(prompt.startswith("Check the supplied editable limitations"))
            self.assertEqual(data["limitations"], {"1": limitations[0], "2": limitations[1]})
            return {"stale": {"1": {"kind": "contradicted", "reason": "正文写明一季度赤字0.7%与债务率22.8%"}}}
        with TemporaryDirectory() as temp:
            path = Path(temp) / "limitations.json"
            body = ["一季度财政赤字占GDP的0.7%。", "政府合并债务率为22.8%。"]
            self.assertEqual(review_mod.current_limitations(limitations, body, model, path), limitations[1:])
            # The checkpoint is reused without another model call.
            self.assertEqual(review_mod.current_limitations(limitations, body, None, path), limitations[1:])

    def test_short_evidence_id_without_e_resolves_to_its_alias(self):
        # Live synthesis returned "@33" for "@E33" in an evidence_ids list.
        eid = "E" + "a" * 24
        result = wire_mod.compact_synthesis_call("Write", {"evidence": {eid: {"summary": "s"}}},
                                            generate=lambda _prompt, _data: {"evidence_ids": ["@1"], "text": "@1 kept"})
        self.assertEqual(result, {"evidence_ids": [eid], "text": "@1 kept"})

    def test_section_request_carries_no_other_unit_evidence_ids(self):
        # Live repairs cited peer/increment IDs from other sections; the model must never see them.
        own, other = "E" + "a" * 24, "E" + "b" * 24
        payload = {"evidence": {own: {"summary": "s"}},
                   "increments": {"decisions": {own: {"relation": "supplement", "related_ids": [other, own]}}},
                   "peer_sections": [{"blocks": [{"kind": "paragraph", "claims": [
                       {"text": "peer", "evidence_ids": [other]}]}]}],
                   "verification": {"judgments": {other: {"note": "x"}}},
                   "feedback": [{"sections": [0, 1], "problem": f"Cite {own} and {other} together."}]}
        scoped = context_mod.unit_scoped(payload, payload["evidence"])
        self.assertEqual(scoped["feedback"][0]["problem"], f"Cite {own} and 其他章节证据 together.")
        self.assertNotIn(other, json.dumps(scoped))
        self.assertEqual(scoped["increments"]["decisions"][own]["related_ids"], [own])
        self.assertEqual(scoped["peer_sections"][0]["blocks"][0]["claims"][0],
                         {"text": "peer", "evidence_ids": []})

    def test_section_heading_repeating_host_title_is_dropped(self):
        # Live DeepSeek repeated the section title as its first heading, rendering h2 and an identical h3.
        title = "石油生产与出口能力"
        paragraph = {"kind": "paragraph", "claims": [{"text": "x", "evidence_ids": ["E" + "a" * 24]}]}
        def section(blocks):
            return dict(candidate=dict(dispositions={}, paragraphs=[{"id": "P1"}]),
                        draft=dict(title=title, blocks=blocks, important_evidence=[], omissions={}, limitations=[]))
        repeated = [{"kind": "heading", "level": 2, "text": title}, paragraph,
                    {"kind": "heading", "level": 2, "text": "产能"}, paragraph]
        draft, *_ = plan_mod.assemble_sections({"title": "总标题", "sections": [{"title": title}]}, [section(repeated)])
        self.assertEqual([(b["level"], b["text"]) for b in draft["blocks"] if b["kind"] == "heading"],
                         [(2, title), (3, "产能")])
        distinct = [{"kind": "heading", "level": 2, "text": "产量"}, paragraph]
        draft, *_ = plan_mod.assemble_sections({"title": "总标题", "sections": [{"title": title}]}, [section(distinct)])
        self.assertEqual([(b["level"], b["text"]) for b in draft["blocks"] if b["kind"] == "heading"],
                         [(2, title), (3, "产量")])

    def test_explicit_output_limit_splits_and_checkpoints_only_pending_blocks(self):
        chunks = [{"chunk_id": str(i)} for i in range(4)]
        calls, snapshots = [], []
        def evaluate(pending, done, errors, attempt):
            ids = [row["chunk_id"] for row in pending]
            calls.append(ids)
            if len(ids) > 2:
                raise host.OutputTruncated("output limit")
            return {cid: cid for cid in ids}
        result = passes_mod.complete_blocks(chunks, evaluate, lambda *_: None, "failed",
                                     save_partial=lambda data: snapshots.append(dict(data)))
        self.assertEqual(calls, [["0", "1", "2", "3"], ["0", "1"], ["2", "3"]])
        self.assertEqual(snapshots, [{"0": "0", "1": "1"}])
        self.assertEqual(set(result), {"0", "1", "2", "3"})
        calls.clear()
        passes_mod.complete_blocks(chunks, evaluate, lambda *_: None, "failed", accepted=snapshots[0])
        self.assertEqual(calls, [["2", "3"]])

    def test_first_pass_partial_success_is_persisted_across_interruption(self):
        fixture = atoms_fixture.AtomWorkflow()
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Resume", [("report.docx", atoms_fixture.word_document())], False)
            state = projects_mod.read_project(folder)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            completed = set()
            def first(prompt, payload):
                if completed:
                    raise ValueError("interrupted")
                result = fixture.extraction(prompt, payload)
                missing = payload["target"][-1]["chunk_id"]
                result["reasons"].pop(missing)
                result["evidence"] = [row for row in result["evidence"] if row["chunk_id"] != missing]
                completed.update(result["reasons"])
                return result
            with self.assertRaisesRegex(ValueError, "interrupted"):
                batches_mod.retrieve_job(folder, state, first)
            def resumed(prompt, payload):
                if "extraction pass" in prompt:
                    self.assertFalse(completed & {row["chunk_id"] for row in payload["target"]})
                return fixture.extraction(prompt, payload)
            batches_mod.retrieve_job(folder, state, resumed)
            self.assertEqual(len(retrieve.read_publication(folder, "catalog")[2]), 4)

    def test_selection_batches_are_concurrent_and_reviewed_twice(self):
        import time
        from threading import Lock
        atoms = {f"E{i:024x}": {"id": f"E{i:024x}", "value": None, "summary": str(i),
                                "source_hash": "unused", "quote_start": 0} for i in range(73)}
        active = peak = calls = 0
        lock = Lock()
        def model(prompt, payload):
            nonlocal active, peak, calls
            self.assertTrue(all("source_hash" not in row for row in payload["atoms"]))
            with lock:
                active += 1
                calls += 1
                peak = max(peak, active)
            try:
                time.sleep(.03)
                if "first" in payload:
                    return {"decisions": dict.fromkeys(payload["first"])}
                return {"decisions": {row["id"]: {"role": "direct", "reason": "Relevant"}
                                      for row in payload["atoms"]}}
            finally:
                with lock:
                    active -= 1
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "4"}), \
                patch.object(contracts_mod, "ATOM_OUTPUT_TOKENS", 24 * 80):
            request = dict(run="sel",objective="Research")
            decisions, receipts = selection_mod.review_selection(Path(temp),request,calls_mod.bounded(model),
                                                       atoms,{},selection_mod.selection_policy(None))
            self.assertEqual((peak, calls), (4, 8))
            self.assertEqual(list(decisions), list(atoms))
            selection.validate_receipts(receipts,decisions)

    def test_synthesis_transport_failure_resumes_completed_draft(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = document.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books)
            calls = Counter()
            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    role = "A" if "source fidelity" in prompt else "B"
                    calls[role] += 1
                    if role == "A" and calls[role] == 1:
                        raise host.ModelTransportError("transport unavailable")
                    return {"issues": []}
                calls["draft"] += 1
                return synthesis_fixture.model_draft(candidate, markdown)
            with self.assertRaises(host.ModelTransportError):
                pipeline_mod.synthesis_job(folder, state, synthesis_fixture.section_model(model))
            pipeline_mod.synthesis_job(folder, state, synthesis_fixture.section_model(model))
            self.assertEqual(calls, {"draft": 1, "A": 3})
            self.assertEqual(state["phase"], "draft_review")

    def test_publication_view_reuses_bytes_and_invalidates_changed_file(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            cache = {}
            with patch.object(retrieve, "read_publication", wraps=retrieve.read_publication) as read:
                first = references_mod.publication_view(folder, "r", cache)
                self.assertIs(references_mod.publication_view(folder, "r", cache), first)
                initial_reads = read.call_count
                self.assertEqual(initial_reads, 2)  # selection and its frozen catalog
                self.assertIs(references_mod.publication_view(folder, "r", cache), first)
                self.assertEqual(read.call_count, initial_reads)
                path = folder / "output/r-catalog/report.html"
                path.write_bytes(path.read_bytes() + b"changed")
                with self.assertRaises(ValueError):
                    references_mod.publication_view(folder, "r", cache)
                self.assertGreater(read.call_count, initial_reads)

    def test_synthesis_prompt_uses_section_output_contract(self):
        model = jobs_mod.ROOT / "skills/research-synthesize/references/model.md"
        self.assertEqual(synthesis_contracts_mod.SYNTHESIS, model.read_text(encoding="utf-8"))
        for key in ("abstract", "blocks", "claims", "important_evidence", "omissions", "limitations"):
            self.assertIn(key, synthesis_contracts_mod.SYNTHESIS)
        self.assertIn('Return only {"blocks":[body blocks]', synthesis_contracts_mod.SYNTHESIS)
        self.assertNotIn('"title": "研究材料"', synthesis_contracts_mod.SYNTHESIS)
        self.assertNotIn('"references": []', synthesis_contracts_mod.SYNTHESIS)
        self.assertNotIn("篇幅仅作审计统计", synthesis_contracts_mod.SYNTHESIS)

    def test_synthesis_capacity_depends_on_evidence_density(self):
        short = {"summary": "Oil growth", "quote": "Oil growth"}
        long = {"summary": "Oil growth " * 1000, "quote": "Oil growth " * 1000}
        self.assertTrue(context_mod.synthesis_fits(context_mod.synthesis_atom_cost(short) for _ in range(65)))
        self.assertFalse(context_mod.synthesis_fits(context_mod.synthesis_atom_cost(long) for _ in range(2)))

    def test_outline_capacity_is_calculated_by_program(self):
        evidence = {f"E{i:024x}": {"summary": "研究事项 " + str(i), "source": "sources/a.txt", "location": f"line {i}"}
                    for i in range(474)}
        calls = []
        def model(prompt, payload):
            calls.append(payload)
            self.assertNotIn("output_tokens", payload)
            self.assertNotIn("bytes", payload["atoms"][0])
            return dict(title="研究材料", topics=["主题"])
        with TemporaryDirectory() as temp:
            path = Path(temp) / "outline.json"
            payload = dict(task=synthesis_fixture.TASK, scope="研究事项")
            outline = plan_mod.synthesis_outline(outline_context(evidence, payload, model), path)
            self.assertGreater(len(outline["sections"]), 1)
            self.assertEqual({section["title"] for section in outline["sections"]}, {"主题"})
            self.assertEqual([i for section in outline["sections"] for i in section["items"]], list(range(474)))
            costs = [context_mod.synthesis_atom_cost(row) for row in evidence.values()]
            self.assertTrue(all(context_mod.synthesis_fits(costs[i] for i in section["items"])
                                for section in outline["sections"]))
            self.assertEqual(plan_mod.synthesis_outline(outline_context(evidence, payload,
                lambda *_: self.fail("accepted outline must be reused")), path), outline)
        self.assertEqual(len(calls), 1)

    def test_outline_capacity_matches_full_prefix_calculation(self):
        evidence = {f"E{i:024x}": {"summary": "研究事项 " + str(i), "source": "sources/a.txt", "location": f"line {i}"}
                    for i in range(12)}
        costs = [(100, 20), (120, 30), (140, 50), (100, 1), (200, 20), (40, 30),
                 (80, 10), (300, 90), (10, 1), (50, 20), (20, 50), (10, 10)]
        payload = dict(task=synthesis_fixture.TASK, scope="研究事项")
        overhead = max(synthesis_contracts_mod.SYNTHESIS_SECTION_PROMPT_RESERVE_BYTES,
                       len(synthesis_contracts_mod.SYNTHESIS.encode("utf-8"))) + len(common.canonical(payload))
        original_fits = context_mod.synthesis_fits
        for output_limit, input_budget in ((100, 10000), (10000, 450)):
            with self.subTest(output_limit=output_limit, input_budget=input_budget), \
                    patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", output_limit), \
                    patch.object(synthesis_contracts_mod, "SYNTHESIS_INPUT_BYTES", overhead + input_budget):
                expected, part = [], []
                for i in range(len(costs)):
                    if part and not original_fits((costs[j] for j in (*part, i)), overhead=overhead):
                        expected.append(part)
                        part = []
                    part.append(i)
                expected.append(part)

                def bounded_fits(rows, **kwargs):
                    rows = list(rows)
                    self.assertLessEqual(len(rows), 2)
                    return original_fits(rows, **kwargs)

                with TemporaryDirectory() as temp, \
                        patch.object(context_mod, "synthesis_atom_cost", side_effect=costs), \
                        patch.object(context_mod, "synthesis_fits", side_effect=bounded_fits):
                    outline = plan_mod.synthesis_outline(outline_context(
                        evidence, payload, lambda *_: dict(title="研究材料", topics=["主题"])),
                        Path(temp) / "outline.json")
                self.assertEqual([section["items"] for section in outline["sections"]], expected)

    def test_outline_assignments_cover_every_atom_in_bounded_batches(self):
        from threading import Lock
        from time import sleep
        lock = Lock()
        active = peak = 0
        evidence = {f"E{i:024x}": {"summary": "研究事项 " + str(i), "source": "sources/a.txt", "location": f"line {i}"}
                    for i in range(493)}
        batches = []
        def model(prompt, data):
            nonlocal active, peak
            if prompt.startswith("Plan one coherent"):
                return {"title": "研究材料", "topics": ["第一类", "第二类"]}
            self.assertTrue(prompt.startswith("Assign each supplied atom"))
            indices = [row["index"] for row in data["groups"]]
            with lock:
                batches.append(indices)
                active += 1
                peak = max(peak, active)
            try:
                sleep(.04)
                self.assertEqual(data["topics"], {"T1": "第一类", "T2": "第二类"})
                return {"assignments": {str(i): f"T{i % 2 + 1}" for i in indices}}
            finally:
                with lock:
                    active -= 1
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "4"}):
            path = Path(temp) / "outline.json"
            payload = dict(task=synthesis_fixture.TASK, scope="研究事项")
            outline = plan_mod.synthesis_outline(outline_context(evidence, payload, model), path)
            self.assertGreater(len(batches), 1)
            self.assertEqual(sorted(i for batch in batches for i in batch), list(range(493)))
            self.assertGreater(peak, 1)
            self.assertLessEqual(peak, 4)
            self.assertEqual(sorted(i for section in outline["sections"] for i in section["items"]), list(range(493)))
            for section in outline["sections"]:
                self.assertEqual(len({i % 2 for i in section["items"]}), 1)
            self.assertEqual(plan_mod.synthesis_outline(outline_context(evidence, payload,
                lambda *_: self.fail("accepted outline must be reused")), path), outline)

    def test_outline_keeps_one_stated_fact_in_one_topic(self):
        """A value stated in text and again in a table belongs to one section, not two."""
        def atom(summary, value=None, institution=None, period=None, indicator="实际GDP增速", geography="阿联酋"):
            return dict(summary=summary, source="sources/a.txt", value_literal=value,
                        original_institution=institution, reference_period=period, indicator=indicator, geography=geography)
        evidence = {f"E{i:024x}": dict(row, location=f"line {i}") for i, row in enumerate([
            atom("世界银行预计2027年增长9.5%", "9.5%", "世界银行", "2027年"),
            atom("世界银行表格：2027f 9.5", "9.5%", "世界银行", "2027f"),
            atom("IMF预计2027年增长9.5%", "9.5%", "IMF", "2027年"),
            atom("定性判断"),
            atom("世界银行预计通胀率9.5%", "9.5%", "世界银行", "2027年", indicator="通胀率"),
            atom("世界银行预计海合会增长9.5%", "9.5%", "世界银行", "2027年", geography="海合会"),
            atom("世界银行预计首季增长9.5%", "9.5%", "世界银行", "2027年第一季度"),
            atom("世界银行预计首季制造业收缩3.0%", "3.0%", "世界银行", "2027年第一季度", indicator="unknown"),
            atom("世界银行预计首季GDP增长3.0%", "3.0%", "世界银行", "2027年第一季度", indicator="unknown")])}
        def model(prompt, data):
            if prompt.startswith("Plan one coherent"):
                return {"title": "研究材料", "topics": ["增长", "财政"]}
            return {"assignments": {str(group["index"]): (
                "T1" if {row["index"] for row in group["atoms"]} & {0, 2, 8} else "T2") for group in data["groups"]}}
        with TemporaryDirectory() as temp:
            outline = plan_mod.synthesis_outline(outline_context(evidence, dict(task=synthesis_fixture.TASK, scope="研究事项"), model),
                                            Path(temp) / "outline.json")
        self.assertEqual([(section["title"], section["items"]) for section in outline["sections"]],
                         [("增长", [0, 1, 2, 8]), ("财政", [3, 4, 5, 6, 7])])

    def grouped_outline(self, rows, topic_of, *, costs=None, output_limit=None):
        """Outline of ``rows`` given in a shuffled order; the model assigns each supplied group by its first summary."""
        evidence = {f"E{i:024x}": dict(dict(source="sources/a.txt", quote_start=0, quote=row["summary"],
                                            chunk_id=row["location"], relation_anchors=[]), **row)
                    for i, row in enumerate(rows)}
        sent = []
        def model(prompt, data):
            if prompt.startswith("Plan one coherent"):
                return {"title": "研究材料", "topics": ["增长", "财政"]}
            sent.extend([[atom["summary"] for atom in group["atoms"]] for group in data["groups"]])
            return {"assignments": {str(group["index"]): topic_of(group["atoms"][0]["summary"])
                                    for group in data["groups"]}}
        patches = [patch.object(context_mod, "synthesis_atom_cost", return_value=(1, costs or 1))]
        if output_limit:
            patches.append(patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", output_limit))
        with TemporaryDirectory() as temp, contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            outline = plan_mod.synthesis_outline(outline_context(
                evidence, dict(task=synthesis_fixture.TASK, scope="研究事项"), model), Path(temp) / "outline.json")
        summaries = [row["summary"] for row in rows]
        return sent, [(section["title"], [summaries[i] for i in section["items"]]) for section in outline["sections"]]

    def test_outline_keeps_one_source_paragraph_and_table_in_one_topic(self):
        """Atoms of one source line or table share a topic and reach the writer in source order."""
        def row(summary, location, **extra):
            return dict(summary=summary, location=location, **extra)
        rows = [row("段落第二句", "line 30", quote_start=20), row("表二行三", "line 12", quote="| 惠誉 | +0.5 |"),
                row("段落首句", "line 30", quote_start=0), row("Word行2", "word/document.xml/body/3/row 2"),
                row("表二行一", "line 10", quote="| 世行 | −1.6 |"),
                # A clause quote of a table row is recognized by its same-chunk row anchor.
                row("表二行二", "line 11", quote="假设复航",
                    relation_anchors=[dict(chunk_id="line 11", quote="| IMF | −3.9 |", quote_start=0)]),
                row("Word行3", "word/document.xml/body/3/row 10"), row("另一表", "line 14", quote="| 迪拜 | 969 |")]
        sent, sections = self.grouped_outline(rows, lambda first: "T2" if first.startswith("表二") else "T1")
        self.assertEqual(sent, [["表二行一", "表二行二", "表二行三"], ["另一表"], ["段落首句", "段落第二句"],
                                ["Word行2", "Word行3"]])
        self.assertEqual(sections, [("增长", ["另一表", "段落首句", "段落第二句", "Word行2", "Word行3"]),
                                    ("财政", ["表二行一", "表二行二", "表二行三"])])

    def test_outline_splits_an_oversized_topic_only_between_source_blocks(self):
        rows = [dict(summary=summary, location=location) for summary, location in (
            ("乙1", "line 3"), ("甲1", "line 1"), ("丙1", "line 5"), ("甲2", "line 1"), ("乙2", "line 3"),
            ("丙2", "line 5"), ("丙3", "line 5"), ("丙4", "line 5"))]
        _, sections = self.grouped_outline(rows, lambda first: "T1", costs=1, output_limit=3)
        # A paragraph larger than one section is the only block that is cut.
        self.assertEqual([items for _, items in sections],
                         [["甲1", "甲2"], ["乙1", "乙2"], ["丙1", "丙2", "丙3"], ["丙4"]])

    def test_outline_groups_a_table_larger_than_one_section_by_row(self):
        rows = [dict(summary=f"行{line}列{column}", location=f"line {line}", quote=f"| 行{line} |", quote_start=column)
                for line in (1, 2, 3) for column in (0, 1)]
        sent, sections = self.grouped_outline(rows, lambda first: "T1", costs=1, output_limit=4)
        self.assertEqual(sent, [["行1列0", "行1列1"], ["行2列0", "行2列1"], ["行3列0", "行3列1"]])
        self.assertEqual([items for _, items in sections],
                         [["行1列0", "行1列1", "行2列0", "行2列1"], ["行3列0", "行3列1"]])

    def test_large_synthesis_budget_concurrency_and_complete_mapping(self):
        from threading import Lock
        from time import sleep
        evidence = {f"E{i:024x}": dict(id=f"E{i:024x}", source="sources/a.txt", location=f"line {i}",
                    quote=f"机构A关于研究事项 {i} 的来源陈述。", summary=f"机构A关于研究事项 {i} 的来源陈述。",
                    original_institution="机构A", value=None, information_type="分析解释")
                    for i in range(70)}
        calls = Counter()
        lock = Lock()
        active = peak = 0
        def model(prompt, data):
            nonlocal active, peak
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": []}
            if prompt.startswith("Plan one coherent"):
                calls["outline"] += 1
                return dict(title="研究材料", topics=["主题 1", "主题 2", "主题 3"])
            if prompt.startswith("Assign each supplied atom"):
                return {"assignments": {str(group["index"]): f'T{group["atoms"][0]["index"] // 24 + 1}' for group in data["groups"]}}
            if prompt.startswith("Audit reviewed sections"):
                calls["audit"] += 1
                return {"issues": []}
            if prompt.startswith("Check the supplied editable limitations"):
                return {"stale": {}}
            if prompt.startswith("Synthesize global abstract"):
                calls["abstract"] += 1
                return {"abstract": [{k: v for k, v in data["sections"][0]["blocks"][0]["claims"][0].items() if k in {"text", "evidence_ids"}}]}
            self.assertLessEqual(len(data["evidence"]), 24)
            with lock:
                active += 1
                peak = max(peak, active)
                calls["section"] += 1
            try:
                sleep(.04)
                candidate, markdown = synthesis_fixture.candidate(data["evidence"])
                draft = synthesis_fixture.model_draft(candidate, markdown)
                del draft["title"], draft["abstract"]
                self.assertIn("omit title and abstract", prompt)
                return draft
            finally:
                with lock:
                    active -= 1
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "4"}):
            candidate, markdown = pipeline_mod.run(context_mod.SynthesisContext(task=synthesis_fixture.TASK, evidence=evidence, books={"sources/a.txt": {"fields": {}}},
                instructions="Synthesize all evidence", payload={"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": evidence, "feedback": []},
                generate=calls_mod.bounded(model), root=Path(temp)))
            self.assertEqual(set(candidate["dispositions"]), set(evidence))
            self.assertEqual(len(candidate["units"]), 70)
            self.assertEqual(calls, {"outline": 1, "section": 3, "audit": 1, "abstract": 1})
            self.assertEqual(peak, 3)
            self.assertEqual(len(document.parse_document(markdown, zh=True)["tree"]), 4)

    def test_assembled_body_never_aliases_section_drafts(self):
        block = {"kind": "paragraph", "claims": [{"text": "机构A陈述。", "evidence_ids": ["E" + "0" * 24]}]}
        section = dict(candidate=dict(paragraphs=[{"id": "P001"}], dispositions={}),
                       draft=dict(title="第一组", blocks=[block], important_evidence=[], omissions={},
                                  limitations=[]))
        outline = dict(title="研究材料", sections=[dict(title="第一组")])
        draft, *_ = plan_mod.assemble_sections(outline, [section])
        draft["blocks"][1]["claims"][0]["evidence_ids"].append("E" + "1" * 24)
        self.assertEqual(section["draft"]["blocks"][0]["claims"][0]["evidence_ids"], ["E" + "0" * 24])

    def run_merged_repeat(self, *, always=False, same_title=False, mixed=False, repair_response=None):
        ids = [f"E{i:024x}" for i in range(4)]
        evidence = {eid: dict(id=eid, source="sources/a.txt", location=f"line {i}",
                    quote=f"机构A关于研究事项 {i} 的来源陈述。", summary=f"机构A关于研究事项 {i} 的来源陈述。",
                    original_institution="机构A", value=None, information_type="分析解释")
                    for i, eid in enumerate(ids)}
        if not same_title:
            fact = "机构A预计2026年石油GDP增长6.5%。"
            for eid in (ids[0], ids[2]):
                evidence[eid].update(quote=fact, summary=fact, indicator="石油GDP增速",
                                     reference_period="2026", value="6.5", value_literal="6.5%", unit="%")
        calls = Counter()
        real_validate = document.validate_sections

        def validate(document, paragraphs, units, rows, *, body_only=False):
            repeats = real_validate(document, paragraphs, units, rows, body_only=body_only)
            if not body_only and same_title and any(ids[2] in refs for _, refs in units.values()):
                return {("早先主题", "同一主题", "2"): [("S003", ids[2])]}
            return repeats

        def model(prompt, data):
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": []}
            if prompt.startswith("Plan one coherent"):
                return dict(title="研究材料", topics=["第一组判断", "第二组判断"])
            if prompt.startswith("Assign each supplied atom"):
                return {"assignments": {str(group["index"]): f'T{group["atoms"][0]["index"] // 2 + 1}' for group in data["groups"]}}
            if prompt.startswith("Audit reviewed sections"):
                return {"issues": []}
            if prompt.startswith("Check the supplied editable limitations"):
                return {"stale": {}}
            if prompt.startswith("Synthesize global abstract"):
                return {"abstract": [{k: v for k, v in data["sections"][0]["blocks"][0]["claims"][0].items()
                                      if k in {"text", "evidence_ids"}}]}
            if prompt.startswith("Repair only the supplied failing blocks"):
                calls["repair"] += 1
                (block,) = data["failing_blocks"]
                self.assertEqual(block["patchable_claims"], [0])
                self.assertIn(ids[3], block["errors"][0])
                if repair_response is not None:
                    return repair_response(block["index"], evidence, ids)
                return {"patches": [dict(block=block["index"], claim=0, text=evidence[ids[3]]["quote"],
                                         evidence_ids=[ids[3]])]}
            calls["section"] += 1
            blocks = []
            for eid, row in data["evidence"].items():
                candidate, markdown = synthesis_fixture.candidate({eid: row})
                part = synthesis_fixture.model_draft(candidate, markdown)
                blocks += part["blocks"]
            if mixed and ids[2] in data["evidence"]:
                blocks = [{"kind": "paragraph", "claims": [
                    {"text": evidence[ids[2]]["quote"].rstrip("。") + "，另有" + evidence[ids[3]]["quote"],
                     "evidence_ids": ids[2:]}]}]
            return {k: v for k, v in dict(part, blocks=blocks).items() if k not in ("title", "abstract")}

        outlines = patch.object(plan_mod, "synthesis_outline", lambda *args: dict(title="研究材料", sections=[
            dict(title="同一主题", items=[0, 1]), dict(title="同一主题", items=[2, 3])])) if same_title             else patch.dict(os.environ)
        def no_progress(ctx, sections, outline, repeats, attempt):
            return sections

        repair = patch.object(pipeline_mod, "repeated_fact_repair", no_progress) if always else patch.dict(os.environ)
        with TemporaryDirectory() as temp, outlines, repair, patch.object(document, "validate_sections", validate):
            result = pipeline_mod.run(context_mod.SynthesisContext(task=synthesis_fixture.TASK, evidence=evidence, books={"sources/a.txt": {"fields": {}}},
                instructions="Synthesize all evidence", payload={"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": evidence, "feedback": []},
                generate=calls_mod.bounded(model), root=Path(temp)))
        return result, calls, ids

    def test_merged_repeated_fact_is_removed_once_by_program_from_the_later_section(self):
        (candidate, markdown), calls, ids = self.run_merged_repeat(always=False)
        self.assertEqual(calls, {"section": 2})  # no model call repairs the repeat
        self.assertEqual(set(candidate["dispositions"]), set(ids))
        self.assertNotIn(ids[2], {eid for unit in candidate["units"] for eid in unit["evidence_ids"]})
        self.assertEqual(candidate["dispositions"][ids[2]]["status"], "omitted")
        self.assertFalse(any(text.startswith("跨节重复数据未能修复") for text in candidate["limitations"]))

    def test_merged_repeat_in_a_later_capacity_split_section_of_the_same_title_is_removed(self):
        (candidate, markdown), calls, ids = self.run_merged_repeat(always=False, same_title=True)
        self.assertEqual(calls, {"section": 2})
        self.assertEqual(candidate["dispositions"][ids[2]]["status"], "omitted")
        self.assertNotIn(ids[2], {eid for unit in candidate["units"] for eid in unit["evidence_ids"]})

    def assert_repeat_disclosed(self, candidate):
        notices = [text for text in candidate["limitations"] if text.startswith("跨节重复数据未能修复")]
        self.assertEqual(notices, ["跨节重复数据未能修复，待研究者复核：『第一组判断』与『第二组判断』均写入6.5%"])

    def test_merged_repeated_fact_that_survives_the_single_repair_is_disclosed(self):
        (candidate, _), _, ids = self.run_merged_repeat(always=True)
        self.assert_repeat_disclosed(candidate)
        self.assertEqual(candidate["dispositions"][ids[2]]["status"], "included")

    def test_merged_repeat_patch_preserves_unique_evidence_in_the_same_sentence(self):
        (candidate, _), calls, ids = self.run_merged_repeat(always=False, mixed=True)
        self.assertEqual(calls, {"section": 2, "repair": 1})
        self.assertEqual(candidate["dispositions"][ids[2]]["status"], "omitted")
        self.assertEqual(candidate["dispositions"][ids[3]]["status"], "included")

    def test_merged_repeat_rejected_patch_preserves_the_original_and_discloses(self):
        requests = []

        def rejected(block, evidence, ids):
            requests.append(block)
            return {"patches": []}

        (candidate, _), _, _ = self.run_merged_repeat(mixed=True, repair_response=rejected)
        self.assert_repeat_disclosed(candidate)
        self.assertEqual(requests, [0, 0])

    def test_merged_repeat_patch_that_loses_unique_evidence_preserves_the_original_and_discloses(self):
        def loses_unique(block, evidence, ids):
            return {"patches": [dict(block=block, claim=0, text=evidence[ids[2]]["quote"],
                                     evidence_ids=[ids[2]])]}

        (candidate, _), _, ids = self.run_merged_repeat(mixed=True, repair_response=loses_unique)
        self.assert_repeat_disclosed(candidate)
        self.assertEqual(candidate["dispositions"][ids[3]]["status"], "included")

    def test_merged_repeat_patch_that_fails_validation_preserves_the_original_and_discloses(self):
        def unsupported(block, evidence, ids):
            return {"patches": [dict(block=block, claim=0, text="机构A预计增长999%。",
                                     evidence_ids=[ids[3]])]}

        (candidate, markdown), _, _ = self.run_merged_repeat(mixed=True, repair_response=unsupported)
        self.assert_repeat_disclosed(candidate)
        self.assertNotIn("999%", markdown)

    def test_merged_repeat_repair_propagates_a_model_quota_error(self):
        def quota_error(block, evidence, ids):
            raise host.ModelQuotaError("quota exhausted")

        with self.assertRaisesRegex(host.ModelQuotaError, "quota exhausted"):
            self.run_merged_repeat(always=False, mixed=True, repair_response=quota_error)

    def test_revisions_fall_back_only_for_new_cross_section_repeats(self):
        first, unique, duplicate = (f"E{i:024x}" for i in range(3))
        fact = "机构A预计2026年石油GDP增长6.5%。"
        explanation = "机构A认为石油增产是增长动力。"
        evidence = {eid: dict(id=eid, source="sources/a.txt", location=f"line {i}",
                             original_institution="机构A", quote=text, summary=text, value=None)
                    for i, (eid, text) in enumerate(((first, fact), (unique, explanation), (duplicate, fact)))}
        for eid in (first, duplicate):
            evidence[eid].update(indicator="石油GDP增速", reference_period="2026",
                                 value="6.5", value_literal="6.5%", unit="%")
        outline = dict(title="研究材料", sections=[dict(title="石油产量"), dict(title="财政收入")])
        task = synthesis_fixture.TASK
        books = {"sources/a.txt": {"fields": {}}}

        def section(index, *cited):
            title = outline["sections"][index]["title"]
            allowed = (first,) if index == 0 else (unique, duplicate)
            claims = [dict(text=evidence[eid]["quote"], evidence_ids=[eid]) for eid in cited]
            draft = dict(blocks=[dict(kind="paragraph", claims=claims)], important_evidence=[allowed[0]])
            candidate, markdown, normalized, *_ = draft_mod.validate_draft(
                draft, {eid: evidence[eid] for eid in allowed}, task, books, section_title=title)
            return dict(candidate=candidate, markdown=markdown, draft=normalized)

        revised = section(1, duplicate, unique)
        for stage in ("section_review", "global_audit"):
            for existing in (False, True):
                with self.subTest(stage=stage, existing=existing), TemporaryDirectory() as temp:
                    ctx = context_mod.SynthesisContext(task=task, evidence=evidence, books=books,
                        instructions="", payload={}, generate=Mock(side_effect=AssertionError("unexpected model call")),
                        root=Path(temp))
                    original = [section(0, first), section(1, unique, duplicate) if existing else section(1, unique)]
                    before = pipeline_mod.merged_validation(ctx, original, outline)
                    notes = []
                    if stage == "section_review":
                        review = ([original[0], revised], notes, [], ["原复核意见"])
                        with patch.object(review_mod, "review_sections", return_value=review), \
                                patch.object(pipeline_mod, "repeated_fact_repair", return_value=None):
                            sections, merged, _, opinions = pipeline_mod.review_and_merge(ctx, outline, original)
                        self.assertEqual(opinions, [] if existing else ["原复核意见"])
                    else:
                        with patch.object(pipeline_mod, "generate_repair", return_value=revised["draft"]):
                            sections, merged, resolved = pipeline_mod.apply_audit(
                                ctx, outline, original, before, [dict(sections=[1], block=0, claim=0)], notes)
                        self.assertEqual(resolved, {0} if existing else set())
                    self.assertEqual(merged[-1].keys(), before[-1].keys())
                    if existing:
                        self.assertTrue(merged[-1])
                        self.assertEqual(sections[1]["draft"]["blocks"], revised["draft"]["blocks"])
                        self.assertEqual(notes, [])
                    else:
                        self.assertEqual((sections, merged), (original, before))
                        self.assertRegex(notes[0], "引入新的跨节定量重复")

    def test_merged_duplicate_subheading_gets_one_targeted_repair_of_the_later_section(self):
        ids = [f"E{i:024x}" for i in range(4)]
        evidence = {eid: dict(id=eid, source="sources/a.txt", location=f"line {i}",
                    quote=f"机构A关于研究事项 {i} 的来源陈述。", summary=f"机构A关于研究事项 {i} 的来源陈述。",
                    original_institution="机构A", value=None, information_type="分析解释")
                    for i, eid in enumerate(ids)}
        calls = Counter()

        def model(prompt, data):
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": []}
            if prompt.startswith("Plan one coherent"):
                return dict(title="研究材料", topics=["第一组判断", "第二组判断"])
            if prompt.startswith("Assign each supplied atom"):
                return {"assignments": {str(group["index"]): f'T{group["atoms"][0]["index"] // 2 + 1}' for group in data["groups"]}}
            if prompt.startswith("Audit reviewed sections"):
                return {"issues": []}
            if prompt.startswith("Check the supplied editable limitations"):
                return {"stale": {}}
            if prompt.startswith("Synthesize global abstract"):
                claim = next(block for block in data["sections"][0]["blocks"] if block["kind"] == "paragraph")["claims"][0]
                return {"abstract": [{k: v for k, v in claim.items() if k in {"text", "evidence_ids"}}]}
            if prompt.startswith("Repair only the supplied failing blocks"):
                calls["repair"] += 1
                self.assertEqual(data["section"], "第二组判断")
                (failing,) = data["failing_blocks"]
                self.assertEqual(failing["block"]["kind"], "heading")
                return {"replacements": [{"index": failing["index"],
                                          "block": dict(failing["block"], text="石油出口通道的具体约束")}]}
            calls["section"] += 1
            blocks, extra = [], []
            for n, (eid, row) in enumerate(data["evidence"].items()):
                candidate, markdown = synthesis_fixture.candidate({eid: row})
                part = synthesis_fixture.model_draft(candidate, markdown)
                heading = "财政收支与外部缓冲的传导路径" if n == 0 else {
                    "第一组判断": "油气产量与出口通道约束", "第二组判断": "银行体系资本与流动性状况"}[data["section"]]
                blocks += [dict(kind="heading", level=2, text=heading), *part["blocks"]]
                extra = part
            return {k: v for k, v in dict(extra, blocks=blocks).items() if k not in ("title", "abstract")}

        with TemporaryDirectory() as temp:
            candidate, markdown = pipeline_mod.run(context_mod.SynthesisContext(task=synthesis_fixture.TASK, evidence=evidence, books={"sources/a.txt": {"fields": {}}},
                instructions="Synthesize all evidence", payload={"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": evidence, "feedback": []},
                generate=calls_mod.bounded(model), root=Path(temp)))
        self.assertEqual(calls, {"section": 2, "repair": 1})
        self.assertIn("石油出口通道的具体约束", markdown)
        self.assertEqual(markdown.count("财政收支与外部缓冲的传导路径"), 1)

    def test_unsectioned_draft_feedback_requires_a_new_synthesis(self):
        with TemporaryDirectory() as temp:
            folder, evidence, state = self.large_synthesis_state(temp)
            snapshot, _ = document.upstream(folder, state["retrieve_run"])
            old_run = "legacy"
            document.prepare_snapshot(folder, old_run, state["task"], snapshot)
            _, work = common.run_paths(folder, old_run, "synthesize")
            candidate, markdown = synthesis_fixture.candidate(evidence)
            projects_mod.save(work / "candidate.json", candidate)
            common.atomic(work / "candidate.md", markdown.encode("utf-8"))
            feedback = [dict(paragraph=candidate["paragraphs"][0]["id"], note="修订建议", source_run=old_run)]
            original = dict(state, synth_run=old_run, phase="draft_review", revision=1)
            projects_mod.save(folder / "state.json", original)
            with self.assertRaisesRegex(ValueError, "旧版未分节草稿不支持段落修订，请重新综合"):
                jobs_mod.mutate(folder, 1, "draft_review", phase="synthesis_queued",
                           synth_run=state["synth_run"], feedback=feedback)
            self.assertEqual(projects_mod.read(folder / "state.json"), original)

            state["feedback"] = feedback
            model = Mock(side_effect=AssertionError("legacy feedback must not call the model"))
            with self.assertRaisesRegex(ValueError, "旧版未分节草稿不支持段落修订，请重新综合"):
                pipeline_mod.synthesis_job(folder, state, model)
            model.assert_not_called()

    def test_partitioned_synthesis_and_targeted_revision(self):
        with TemporaryDirectory() as temp, patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = document.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            calls = Counter()
            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": []}
                if prompt.startswith("Plan one coherent"):
                    calls["outline"] += 1
                    return dict(title="石油经济材料", topics=["第一组判断", "第二组判断"])
                if prompt.startswith("Assign each supplied atom"):
                    return {"assignments": {str(group["index"]): f'T{group["atoms"][0]["index"] // 2 + 1}' for group in payload["groups"]}}
                if prompt.startswith("Audit reviewed sections"):
                    calls["audit"] += 1
                    return {"issues": []}
                if prompt.startswith("Check the supplied editable limitations"):
                    return {"stale": {}}
                if prompt.startswith("Synthesize global abstract"):
                    self.assertNotIn("evidence", payload)
                    calls["abstract"] += 1
                    return {"abstract": [{k: v for k, v in payload["sections"][0]["blocks"][0]["claims"][0].items() if k in {"text", "evidence_ids"}}]}
                section = payload["section"]
                calls[section] += 1
                candidate, markdown = synthesis_fixture.candidate(payload["evidence"])
                return synthesis_fixture.model_draft(candidate, markdown.replace("# 测试材料", "# " + section))
            pipeline_mod.synthesis_job(folder, state, model)
            work = folder / "output/.synthesize-s"
            first = projects_mod.read(work / "candidate.json")
            self.assertEqual(set(first["dispositions"]), set(evidence))
            self.assertEqual(len(first["units"]), len({row["id"] for row in first["units"]}))
            self.assertIn("## 二、第二组判断", (work / "candidate.md").read_text(encoding="utf-8"))
            self.assertEqual(calls, {"outline": 1, "第一组判断": 1, "第二组判断": 1, "audit": 1, "abstract": 1})
            state.update(synth_run="rev", feedback=[dict(paragraph=first["paragraphs"][0]["id"],
                note="修订第一组", source_run="s")])
            pipeline_mod.synthesis_job(folder, state, model)
            self.assertEqual(calls, {"outline": 1, "第一组判断": 2, "第二组判断": 1, "audit": 2, "abstract": 2})
            pipeline_mod.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")

    def test_global_audit_is_one_disclosure_not_a_rebuild(self):
        with TemporaryDirectory() as temp, patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = document.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            calls = Counter()

            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": []}
                if prompt.startswith("Plan one coherent"):
                    calls["outline"] += 1
                    return dict(title="石油经济材料", topics=["第一组判断", "第二组判断"])
                if prompt.startswith("Assign each supplied atom"):
                    return {"assignments": {str(group["index"]): f'T{group["atoms"][0]["index"] // 2 + 1}' for group in payload["groups"]}}
                if prompt.startswith("Audit reviewed sections"):
                    calls["global"] += 1
                    self.assertTrue(all(row["blocks"] for row in payload["sections"]))
                    self.assertEqual(set(payload["evidence"]), set(evidence))
                    return {"issues": [{"sections": [0], "problem": "修正第一组跨节逻辑"}]}
                if prompt.startswith("Check the supplied editable limitations"):
                    return {"stale": {}}
                if prompt.startswith("Synthesize global abstract"):
                    calls["abstract"] += 1
                    return {"abstract": [{k: v for k, v in payload["sections"][0]["blocks"][0]["claims"][0].items()
                                          if k in {"text", "evidence_ids"}}]}
                section = payload["section"]
                calls[section] += 1
                candidate, markdown = synthesis_fixture.candidate(payload["evidence"])
                return synthesis_fixture.model_draft(candidate, markdown.replace("# 测试材料", "# " + section))

            pipeline_mod.synthesis_job(folder, state, model)
            first = projects_mod.read(folder / "output/.synthesize-s/candidate.json")
            self.assertEqual(calls, {"outline": 1, "第一组判断": 1, "第二组判断": 1, "global": 1, "abstract": 1})
            self.assertTrue(any(text.endswith("修正第一组跨节逻辑") for text in first["limitations"]))
            pipeline_mod.synthesis_job(folder, state, model)
            self.assertEqual(calls, {"outline": 1, "第一组判断": 1, "第二组判断": 1, "global": 1, "abstract": 1})
            state.update(synth_run="rev", feedback=[dict(paragraph=first["paragraphs"][0]["id"],
                         note="再次修订第一组", source_run="s")])
            pipeline_mod.synthesis_job(folder, state, model)
            self.assertEqual(calls, {"outline": 1, "第一组判断": 2, "第二组判断": 1, "global": 2, "abstract": 2})
            pipeline_mod.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")

    def large_synthesis_model(self, calls, *, write):
        """Two-topic large synthesis; write(section, payload) returns the evidence a draft cites."""
        def model(prompt, payload):
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": []}
            if prompt.startswith("Plan one coherent"):
                return {"title": "研究材料", "topics": ["第一组", "第二组"]}
            if prompt.startswith("Assign each supplied atom"):
                return {"assignments": {str(group["index"]): f'T{group["atoms"][0]["index"] // 2 + 1}' for group in payload["groups"]}}
            if prompt.startswith("Repair only the supplied failing blocks"):
                additions = [{"after": -1, "block": {"kind": "paragraph", "claims": [
                    {"text": payload["evidence"][eid]["summary"], "evidence_ids": [eid]}]}}
                    for eid in payload["missing_important_evidence"] if eid in payload["evidence"]]
                patches = [{"block": row["index"], "claim": claim, "text": row["claims"][claim]["text"],
                            "evidence_ids": row["block"]["claims"][claim]["evidence_ids"]}
                           for row in payload["failing_blocks"] for claim in row["patchable_claims"]]
                return {"patches": patches, "additions": additions}
            if prompt.startswith("Audit reviewed sections"):
                calls["global"] += 1
                return {"issues": [{"sections": [0], "problem": "第一组与第二组重复陈述，应删除重复"}]
                        if calls["global"] == 1 else []}
            if prompt.startswith("Check the supplied editable limitations"):
                return {"stale": {}}
            if prompt.startswith("Synthesize global abstract"):
                return {"abstract": [{k: v for k, v in payload["sections"][0]["blocks"][0]["claims"][0].items()
                                      if k in {"text", "evidence_ids"}}]}
            section = payload["section"]
            calls[section] += 1
            candidate, markdown = synthesis_fixture.candidate(write(section, payload))
            return synthesis_fixture.model_draft(candidate, markdown.replace("# 测试材料", "# " + section))
        return model

    def large_synthesis_state(self, temp):
        folder = synthesis_fixture.project(Path(temp) / "project")
        synthesis_fixture.retrieval(folder, "r")
        _, evidence = document.upstream(folder, "r")
        books = {row["source"]: {"fields": {}} for row in evidence.values()}
        return folder, evidence, dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                                      feedback=[], frozen_books=books, history=[])

    def test_review_revision_that_drops_important_evidence_is_rejected(self):
        with TemporaryDirectory() as temp, patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder, evidence, state = self.large_synthesis_state(temp)

            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    if "sections" not in payload["draft"]:
                        return {"issues": []}
                    return {"issues": [dict(severity="major", target="第一组", section=0, block=0, claim=0,
                                            problem="删除重复表述", evidence="来源原句", suggestion="删除该主张")]}
                if prompt.startswith("COLLABORATION main"):
                    # Re-cite the sentence to another evidence item of its section: the original evidence is dropped.
                    other = next(iter(payload["focus"]["candidates"]))
                    return {"patches": [dict(section=0, block=0, claim=0, text="该事项另有说明。",
                                             evidence_ids=[other])]}
                if prompt.startswith("COLLABORATION targeted"):
                    return {"checks": {"A1": {"status": "resolved", "reason": "已删除"}}, "regressions": []}
                if prompt.startswith("Plan one coherent"):
                    return {"title": "研究材料", "topics": ["第一组", "第二组"]}
                if prompt.startswith("Assign each supplied atom"):
                    return {"assignments": {str(group["index"]): f'T{group["atoms"][0]["index"] // 2 + 1}' for group in payload["groups"]}}
                if prompt.startswith("Audit reviewed sections"):
                    return {"issues": []}
                if prompt.startswith("Check the supplied editable limitations"):
                    return {"stale": {}}
                if prompt.startswith("Synthesize global abstract"):
                    return {"abstract": [{k: v for k, v in payload["sections"][0]["blocks"][0]["claims"][0].items()
                                          if k in {"text", "evidence_ids"}}]}
                section = payload["section"]
                candidate, markdown = synthesis_fixture.candidate(payload["evidence"])
                return synthesis_fixture.model_draft(candidate, markdown.replace("# 测试材料", "# " + section))

            pipeline_mod.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review")
            candidate = projects_mod.read(folder / "output/.synthesize-s/candidate.json")
            self.assertEqual({d["status"] for d in candidate["dispositions"].values()}, {"included"})
            self.assertTrue(any(text.startswith(collaboration_mod.OPEN_PREFIX + "「第一组」复核修订未通过程序校验")
                                for text in candidate["limitations"]))

    def test_revision_migrates_unaffected_sections_from_an_older_format(self):
        # A draft accepted before an upgrade cites references in its old format; returning one paragraph
        # must recompile its verified unaffected sections in the current format instead of aborting.
        with TemporaryDirectory() as temp, patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder, evidence, state = self.large_synthesis_state(temp)
            calls = Counter()
            model = self.large_synthesis_model(calls, write=lambda section, payload: payload["evidence"])
            current = references_mod.reference_rows
            legacy = lambda *args: [dict(row, provenance="旧版来源路径/" + row["provenance"]) for row in current(*args)]
            with patch.object(references_mod, "reference_rows", legacy):
                pipeline_mod.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review")
            first = projects_mod.read(folder / "output/.synthesize-s/candidate.json")
            state.update(synth_run="rev", feedback=[dict(paragraph=first["paragraphs"][0]["id"],
                         note="修订第一组", source_run="s")])
            pipeline_mod.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review", state.get("error"))
            revised = projects_mod.read(folder / "output/.synthesize-rev/candidate.json")
            self.assertTrue(revised["references"])
            self.assertFalse(any(row["provenance"].startswith("旧版来源路径/") for row in revised["references"]))
            self.assertEqual(calls["第二组"], 1)

    def test_required_but_unwritten_evidence_is_an_unresolved_omission(self):
        with TemporaryDirectory() as temp, patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder, evidence, state = self.large_synthesis_state(temp)
            skipped = sorted(evidence)[0]
            write = lambda section, payload: {eid: row for eid, row in payload["evidence"].items() if eid != skipped}
            model = self.large_synthesis_model(Counter(), write=write)
            def without_repair(prompt, payload):
                if prompt.startswith("Repair only the supplied failing blocks"):
                    return {"additions": []}
                return model(prompt, payload)
            pipeline_mod.synthesis_job(folder, state, without_repair)
            self.assertEqual(state["phase"], "draft_review")
            decision = projects_mod.read(folder / "output/.synthesize-s/candidate.json")["dispositions"][skipped]
            self.assertEqual(decision["status"], "omitted")
            self.assertTrue(decision["important"])
            self.assertEqual(decision["reason"],
                             synthesis_contracts_mod.UNRESOLVED_OMISSION[True] + synthesis_contracts_mod.OMISSION_UNWRITTEN[True])

    def test_selection_batch_size_budget(self):
        rows = [{"id": str(i), "quote": "中" * 3000} for i in range(6)]
        self.assertEqual(list(selection_mod.selection_batches(rows, max_bytes=10000)),
                         [(i, i + 1) for i in range(6)])
        self.assertEqual(list(selection_mod.selection_batches([{}] * 136)), [(0, 136)])

    def test_persistent_global_audit_finding_is_disclosed_without_blocking(self):
        with TemporaryDirectory() as temp, patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = document.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            calls, checked = Counter(), []
            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": []}
                if prompt.startswith("Plan one coherent"):
                    calls["outline"] += 1
                    return {"title": "研究材料", "topics": ["第一组", "第二组"]}
                if prompt.startswith("Assign each supplied atom"):
                    return {"assignments": {str(group["index"]): f'T{group["atoms"][0]["index"] // 2 + 1}' for group in payload["groups"]}}
                if prompt.startswith("Audit reviewed sections"):
                    calls["global"] += 1
                    self.assertTrue(all(set(row) == {"title", "blocks", "section_index"} for row in payload["sections"]))
                    return {"issues": [{"sections": [1, 0], "block": 0, "claim": 0,
                                        "problem": "修正跨节重复陈述"}] if calls["global"] <= 3 else []}
                if prompt.startswith("Check the supplied editable limitations"):
                    checked.extend(payload["limitations"].values())
                    self.assertIn("evidence", payload)
                    return {"stale": {key: {"kind": "absent", "reason": "正文已不含此问题"}
                                      for key in payload["limitations"]}}
                if prompt.startswith("Synthesize global abstract"):
                    self.assertNotIn("evidence", payload)
                    calls["abstract"] += 1
                    return {"abstract": [{k: v for k, v in payload["sections"][0]["blocks"][0]["claims"][0].items() if k in {"text", "evidence_ids"}}]}
                section = payload["section"]
                calls[section] += 1
                candidate, markdown = synthesis_fixture.candidate(payload["evidence"])
                return synthesis_fixture.model_draft(candidate, markdown.replace("# 测试材料", "# " + section))
            pipeline_mod.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review")
            self.assertEqual(calls, {"outline": 1, "第一组": 1, "第二组": 3, "global": 1, "abstract": 1})
            mapping = common.load_record(folder / "checkpoints/s/large/mapping.json")["paragraphs"]
            paragraph, = [int(pid[1:]) for pid, row in mapping.items()
                          if row == {"section": 1, "paragraph": "P001"}]
            self.assertGreater(paragraph, 1)
            pipeline_mod.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")
            report = common.unseal(projects_mod.read(folder / "output/s/synthesis.json"))
            finding, = [text for text in report["limitations"] if text.endswith("修正跨节重复陈述")]
            self.assertIn(f"「第二组」（第2节第{paragraph}段第1句）、「第一组」（第1节）", finding)
            self.assertFalse(any("修正跨节重复陈述" in text for text in checked))

    def test_unresolved_findings_follow_assembled_headings_after_partitions_merge(self):
        task = synthesis_fixture.TASK
        titles = ["共同主题", "共同主题", "无正文主题", "后续主题"]
        sections = [dict(draft=dict(title=title, blocks=[dict(kind="paragraph", claims=[])]))
                    for title in titles]
        mapping = {f"P{number:03}": dict(section=section, paragraph="P001")
                   for number, section in enumerate((0, 1, 3), 1)}
        markdown = ("# 总标题\n\n## 一、共同主题\n\n<!-- P001 -->\n第一段正文。\n\n"
                    "<!-- P002 -->\n第二段正文。\n\n## 二、后续主题\n\n<!-- P003 -->\n第三段正文。")
        locations = pipeline_mod.assembled_section_locations(document.parse_document(markdown, zh=True), mapping, True)
        self.assertEqual(locations, {0: (1, titles[0]), 1: (1, titles[1]), 3: (2, titles[3])})
        note = pipeline_mod.reader_finding(dict(sections=[1, 0, 3, 2], block=0, problem="需要复核"),
                                           sections=sections, mapping=mapping, task=task, locations=locations)
        self.assertIn("「共同主题」（第1节第2段）、「后续主题」（第2节）、涉及未成段的内容", note)

    def test_resume_with_legacy_mapping_receipt_reuses_all_model_steps(self):
        with TemporaryDirectory() as temp, patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder, _, state = self.large_synthesis_state(temp)
            calls = Counter()
            fixture_model = self.large_synthesis_model(calls, write=lambda _, payload: payload["evidence"])

            def model(prompt, payload):
                if prompt.startswith("Audit reviewed sections"):
                    calls["global"] += 1
                    return {"issues": [{"sections": [1, 0], "block": 0, "problem": "有待核对"}]}
                return fixture_model(prompt, payload)

            def old_finding(issue, *, sections, mapping, task, locations):
                return collaboration_mod.OPEN_PREFIX + "「第二组」（第2节第3段）、「第一组」（第1节）：有待核对"

            original_save = projects_mod.save

            def interrupt(path, value):
                if path.name == "candidate.json":
                    raise OSError("模拟回执已落盘、候选稿尚未写入的中断")
                return original_save(path, value)

            with patch.object(pipeline_mod, "reader_finding", side_effect=old_finding), \
                    patch.object(projects_mod, "save", side_effect=interrupt):
                with self.assertRaisesRegex(OSError, "回执已落盘"):
                    pipeline_mod.synthesis_job(folder, state, model)
            receipt_path = folder / "checkpoints/s/large/mapping.json"
            previous_receipt = receipt_path.read_bytes()
            cached_calls = calls.copy()
            pipeline_mod.synthesis_job(folder, state, model)
            self.assertEqual(calls, cached_calls)
            self.assertEqual(state["phase"], "draft_review")
            self.assertEqual(receipt_path.read_bytes(), previous_receipt)
            candidate = projects_mod.read(folder / "output/.synthesize-s/candidate.json")
            self.assertTrue(any(note.endswith("「第二组」（第2节第3段）、「第一组」（第1节）：有待核对")
                                for note in candidate["limitations"]))

    def test_open_abstract_finding_is_disclosed(self):
        with TemporaryDirectory() as temp, patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = document.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            issue = dict(severity="major", target="abstract", problem="摘要数值无正文支持",
                         evidence="Fixture", suggestion="Remove it")
            checked = []
            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": [issue] if set(payload["draft"]) == {"abstract"} else []}
                if prompt.startswith("COLLABORATION main"):
                    return payload["draft"]
                if prompt.startswith("COLLABORATION targeted"):
                    return {"checks": {key: dict(status="unresolved", reason="Fixture")
                                       for key in payload["issues"]}, "regressions": []}
                if prompt.startswith("Plan one coherent"):
                    return {"title": "研究材料", "topics": ["第一组", "第二组"]}
                if prompt.startswith("Assign each supplied atom"):
                    return {"assignments": {str(group["index"]): f'T{group["atoms"][0]["index"] // 2 + 1}' for group in payload["groups"]}}
                if prompt.startswith("Audit reviewed sections"):
                    return {"issues": []}
                if prompt.startswith("Check the supplied editable limitations"):
                    checked.extend(payload["limitations"].values())
                    return {"stale": {key: {"kind": "absent", "reason": "正文已不含此问题"}
                                      for key in payload["limitations"]}}
                if prompt.startswith("Synthesize global abstract"):
                    return {"abstract": [{k: v for k, v in payload["sections"][0]["blocks"][0]["claims"][0].items() if k in {"text", "evidence_ids"}}]}
                candidate, markdown = synthesis_fixture.candidate(payload["evidence"])
                return synthesis_fixture.model_draft(candidate, markdown.replace("# 测试材料", "# " + payload["section"]))
            pipeline_mod.synthesis_job(folder, state, model)
            note = "abstract：摘要数值无正文支持"
            self.assertFalse(any(note in text for text in checked))
            self.assertTrue(any(text.endswith(note) for text in
                                projects_mod.read(folder / "output/.synthesize-s/candidate.json")["limitations"]))

    def test_selection_truncation_splits_only_failed_batch_and_keeps_first_decisions(self):
        atoms = {f"E{i:024x}": {"id": f"E{i:024x}", "summary": str(i)} for i in range(4)}
        calls = []
        def model(prompt, payload):
            ids = [row["id"] for row in payload["atoms"]]
            self.assertTrue(all(i.isdecimal() for i in ids))
            reviewing = "first" in payload
            calls.append((reviewing, len(ids)))
            if reviewing and len(ids) > 2:
                raise host.OutputTruncated("fixture limit")
            if reviewing:
                return {"decisions": dict.fromkeys(ids)}
            return {"decisions": {i: {"role": "direct", "reason": "Relevant"} for i in ids}}
        with TemporaryDirectory() as temp:
            request = dict(run="sel",objective="Research")
            decisions, receipts = selection_mod.review_selection(Path(temp),request,model,atoms,{},selection_mod.selection_policy(None))
            self.assertEqual(calls, [(False, 4), (True, 4), (True, 2), (True, 2)])
            self.assertEqual(set(decisions), set(atoms))
            selection.validate_receipts(receipts,decisions)

    def test_selection_invalid_json_and_partial_coverage_retry_only_pending_ids(self):
        atoms = {f"E{i:024x}": {"id": f"E{i:024x}", "summary": str(i)} for i in range(4)}
        calls = []
        def model(prompt, payload):
            ids = [row["id"] for row in payload["atoms"]]
            reviewing = "first" in payload
            calls.append((reviewing, ids))
            self.assertIn(json.dumps(ids), prompt)
            if len(calls) == 1:
                raise host.InvalidModelOutput("malformed JSON")
            if len(calls) == 2:
                self.assertIn("malformed JSON", prompt)
                ids = ids[:2]
            if reviewing:
                self.assertEqual(set(payload["first"]), set(ids))
                return {"decisions": dict.fromkeys(ids[:2])}
            return {"decisions": {i: {"role": "direct", "reason": "Relevant"} for i in ids}}
        with TemporaryDirectory() as temp:
            request = dict(run="sel",objective="Research")
            decisions, receipts = selection_mod.review_selection(Path(temp),request,model,atoms,{},selection_mod.selection_policy(None))
            self.assertEqual(calls, [(False, ["0", "1", "2", "3"]), (False, ["0", "1", "2", "3"]),
                                     (False, ["2", "3"]), (True, ["0", "1", "2", "3"]), (True, ["2", "3"])])
            self.assertEqual(set(decisions), set(atoms))
            selection.validate_receipts(receipts,decisions)

    def test_selection_retries_invalid_rows_without_repeating_valid_ones(self):
        atoms = {f"E{i:024x}": {"id": f"E{i:024x}", "summary": str(i)} for i in range(3)}
        calls = []
        valid = {"role": "direct", "reason": "Relevant"}
        def model(prompt, payload):
            ids = [row["id"] for row in payload["atoms"]]
            reviewing = "first" in payload
            calls.append((reviewing, ids))
            self.assertIn(json.dumps(ids), prompt)
            if len(calls) == 1:
                return {"decisions": {"0": valid, "1": {"role": "unknown", "reason": "bad"}}}
            if len(calls) == 2:
                self.assertEqual(ids, ["1", "2"])
                self.assertIn("1: invalid selection", prompt)
                return {"decisions": {"0": valid, "1": valid, "2": valid}}
            if len(calls) == 3:
                self.assertIn("unknown or already accepted IDs: 0", prompt)
                return {"decisions": dict.fromkeys(ids, valid)}
            if len(calls) == 4:
                return {"decisions": {"0": None, "1": {"role": "exclude", "reason": ""}, "2": None}}
            self.assertEqual(ids, ["1"])
            return {"decisions": {"1": {"role": "exclude", "reason": "Outside scope"}}}
        with TemporaryDirectory() as temp:
            request = dict(run="sel",objective="Research")
            decisions, receipts = selection_mod.review_selection(Path(temp),request,model,atoms,{},selection_mod.selection_policy(None))
            self.assertEqual(calls, [(False, ["0", "1", "2"]), (False, ["1", "2"]),
                                     (False, ["1", "2"]), (True, ["0", "1", "2"]), (True, ["1"])])
            selection.validate_receipts(receipts,decisions)
            self.assertEqual(set(decisions), set(atoms))
            self.assertEqual(decisions[f"E{1:024x}"]["role"], "exclude")

    def test_selection_transport_error_is_not_retried(self):
        atoms = {"E" + "0" * 24: {"id": "E" + "0" * 24, "summary": "Claim"}}
        calls = []
        def model(prompt, payload):
            calls.append(prompt)
            raise host.ModelTransportError("offline")
        with TemporaryDirectory() as temp:
            request = dict(run="sel",objective="Research")
            with self.assertRaisesRegex(host.ModelTransportError, "offline"):
                selection_mod.review_selection(Path(temp),request,model,atoms,{},selection_mod.selection_policy(None))
            self.assertEqual(len(calls), 1)
            self.assertFalse(list(Path(temp).rglob("*.json")))

    def test_identical_selection_and_synthesis_reuse(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, _, evidence, _ = retrieve.read_publication(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": []}
                return synthesis_fixture.model_draft(candidate, markdown)
            pipeline_mod.synthesis_job(folder, state, synthesis_fixture.section_model(model))
            pipeline_mod.publish(folder, state, None)
            state.update(synth_run="new")
            def forbidden(*args):
                self.fail("identical task must not call AI")
            with patch.object(document, "upstream", wraps=document.upstream) as upstream:
                pipeline_mod.synthesis_job(folder, state, forbidden)
                upstream.assert_called_once()
            self.assertEqual((state["phase"], state["synth_run"]), ("published", "s"))

    def test_document_first_capacity_and_heading(self):
        rows = [dict(chunk_id=str(i), kind="paragraph", text="Publication credits", location=str(i))
                for i in range(65)]
        groups = list(batches_mod.batch_context(rows))
        self.assertEqual([(start, end) for start, end, _, _ in groups], [(0, 65)])
        with patch.object(contracts_mod, "ATOM_OUTPUT_TOKENS", 20 * batches_mod.atom_output_estimate({"text": "Publication credits"}, 0)):
            rows[15]["kind"] = "heading"
            groups = list(batches_mod.batch_context(rows))
        self.assertEqual(groups[0][1], 15)
        self.assertEqual([r["chunk_id"] for _, _, group, _ in groups for r in group],
                         [r["chunk_id"] for r in rows])

    def test_parallel_transport_failure_stops_new_requests(self):
        calls = []
        def model(prompt, payload):
            calls.append(payload)
            raise host.ModelTransportError("offline")
        def worker(item, generate):
            return generate("test", item)
        with patch.object(calls_mod, "retrieval_worker_count", return_value=1):
            with self.assertRaisesRegex(host.ModelTransportError, "offline"):
                calls_mod.fan_out(range(12), worker, model)
        self.assertEqual(calls, [0])

    def test_document_batch_concurrency_profile(self):
        import time
        from threading import Lock
        lock = Lock()
        fixture = atoms_fixture.AtomWorkflow()

        def measure(uploads):
            active = peak = calls = 0
            def model(prompt, data):
                nonlocal active, peak, calls
                with lock:
                    active += 1
                    calls += 1
                    peak = max(peak, active)
                try:
                    time.sleep(.035)
                    if prompt.startswith("COLLABORATION independent"):
                        return {"issues": []}
                    return fixture.extraction(prompt, data)
                finally:
                    with lock:
                        active -= 1
            with TemporaryDirectory() as temp, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": temp, "RESEARCH_RETRIEVAL_WORKERS": "4"
            }):
                folder = atoms_fixture.staged_project("alice", "Concurrency", uploads, False)
                state = projects_mod.read_project(folder)
                state.update(retrieve_run="catalog", feedback=[], correct=[])
                start = time.perf_counter()
                batches_mod.retrieve_job(folder, state, calls_mod.bounded(model))
                elapsed = time.perf_counter() - start
                self.assertEqual(state["phase"], "evidence_review")
                return peak, calls, round(elapsed, 3)
        short = measure([(f"{i}.txt", f"Oil output increased in region {letter}.".encode())
                         for i, letter in enumerate("ABCD")])
        with patch.object(contracts_mod, "ATOM_OUTPUT_TOKENS", 20 * batches_mod.atom_output_estimate({"text": "Oil output increased in region A."}, 0)):
            long = measure([("long.txt", "\n".join(
                f"Oil output increased in region {chr(65 + i % 26)}." for i in range(80)).encode())])
        print("CONCURRENCY_PROFILE short_files=%s multi_batch=%s" % (short, long), flush=True)
        self.assertEqual(short[:2], (4, 8))
        self.assertEqual(long[:2], (4, 8))
