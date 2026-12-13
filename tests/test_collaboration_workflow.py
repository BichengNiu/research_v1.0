"""Real orchestration and existing stage validators with scripted model responses."""
import json
import os
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from collections import Counter

from research_app import workflow as app
import test_atom_workflow as atoms_fixture
import test_synthesize as synthesis_fixture
import test_analyze as analysis_fixture


def sentence_patch(draft, block=0, claim=0, **extra):
    """A sentence patch that keeps the named sentence's text and citations."""
    old = draft["blocks"][block]["claims"][claim]
    return {"patches": [dict(block=block, claim=claim, text=old["text"], evidence_ids=old["evidence_ids"], **extra)]}


class CollaborationWorkflow(unittest.TestCase):
    def test_successful_model_response_is_cached_before_validation_and_reused(self):
        with TemporaryDirectory() as temp:
            progress = app.JobProgress()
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
                raise app.host.InvalidModelOutput("bad JSON")
            failing = progress.counted(invalid, phase="synthesis_queued")
            with self.assertRaises(app.host.InvalidModelOutput):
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
            state = app.read_project(folder)
            app.bibliography(folder, state, model)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            self.assertEqual(state["phase"], "evidence_review")
            _, catalog_audit, atoms, catalog_hash = app.retrieve.read_publication(folder, "catalog")
            self.assertEqual(len(atoms), 4)
            atom_receipts = catalog_audit["profiles"][0]["coverage"]["review_receipts"]
            self.assertTrue(atom_receipts)
            self.assertTrue(all(len(receipt) == 64 for receipt in atom_receipts.values()))
            self.assertFalse((folder / "checkpoints" / "catalog").exists())
            request = dict(run="selection",objective="Compare oil growth")
            policy = app.selection_policy(None)
            decisions, reviewed = app.review_selection(folder,request,model,atoms,{},policy)
            app.selection.publish(folder,request["run"],"catalog",request["objective"],decisions,
                                  catalog_hash=catalog_hash,review_receipts=reviewed,policy=policy)
            _, evidence = app.synthesize.upstream(folder, request["run"])
            self.assertEqual(len(evidence), 1)
            plan, _, _, _ = app.retrieve.read_publication(folder, request["run"])
            receipts = plan["selection"]["review_receipts"]
            app.selection.validate_receipts(receipts, plan["selection"]["decisions"])
            self.assertEqual(set(receipts[0]["ids"]), set(atoms))
            changed = dict(plan["selection"]["decisions"])
            eid = receipts[0]["ids"][0]
            changed[eid] = dict(changed[eid], reason="tampered")
            with self.assertRaisesRegex(ValueError, "differ from reviewed result"):
                app.selection.validate_receipts(receipts, changed)
            self.assertEqual(Counter(seen), {"selection": 2})
            self.assertEqual(app.review_selection(folder,request,lambda *_: self.fail("Selection should be reused"),
                                 atoms,{},policy),(decisions,reviewed))
            state.update(retrieve_run="catalog-next")
            app.retrieve_job(folder, state, lambda *_: self.fail("Accepted atoms should be reused"))

    def test_synthesis_dialogue_and_analysis_reviewed_before_publication(self):
        stages = []
        dialogue_drafts = []
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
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
            app.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review")
            state.update(history=[])
            app.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")
            state = dict(analysis_run="a", analysis_request=dict(retrieve_run="r", synthesis_run=None,
                         task=analysis_fixture.TASK_A), analysis_revision=0)
            app.analysis_dialogue_job(folder, state, model)
            self.assertEqual(state["phase"], "analysis_review")
            app.analysis_execute_job(folder, state, model)
            self.assertEqual(state["phase"], "analysis_published")
            self.assertEqual(app.analyze.verify(folder, "a")["status"], "provisional")
            self.assertEqual(Counter(stages), {"synthesis": 1, "analysis-dialogue": 2, "analysis": 2})
            self.assertEqual(len(dialogue_drafts), 2)
            self.assertIn("evidence_ids", dialogue_drafts[1])

    def test_invalid_metadata_prevents_initialization(self):
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.txt", b"Report")], False)
            with patch.object(app.host, "model", return_value={"invalid": []}):
                app.work_once(folder, "test-key")
            state = app.read_project(folder)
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
            state = app.read_project(folder)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            _, audit, evidence, _ = app.retrieve.read_publication(folder, "catalog")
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
            state = app.read_project(folder)
            state.update(retrieve_run="missing", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            self.assertEqual(len(app.retrieve.read_publication(folder, "missing")[2]), 4)
        self.assertEqual(feedback[1:], ["no review was returned for this block; return exactly one review per target block"])

    def test_failed_review_retries_only_unaccepted_blocks(self):
        fixture = atoms_fixture.AtomWorkflow()
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = app.read_project(folder)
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
                app.retrieve_job(folder, state, bad)
            self.assertEqual(len(failed), 3)
            self.assertEqual(len(set(failed)), 1)
            calls = []
            def repaired(prompt, payload):
                self.assertNotIn("extraction pass", prompt)
                calls.append([row["chunk_id"] for row in payload["chunks"]])
                return fixture.extraction(prompt, payload)
            app.retrieve_job(folder, state, repaired)
            self.assertEqual(calls, [[failed[0]]])
            self.assertEqual(len(app.retrieve.read_publication(folder, "retry")[2]), 4)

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
            state = app.read_project(folder)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            _, audit, evidence, _ = app.retrieve.read_publication(folder, "catalog")
            self.assertEqual(len(evidence), 4)
            self.assertEqual(feedback, [])
            self.assertEqual(audit["status"], "provisional")
            notes = [note for profile in audit["profiles"] for note in profile["coverage"].get("unresolved", [])]
            self.assertEqual(notes, [dict(chunk_id=flagged[0], reason="Check attribution")])

    def test_writer_correction_and_unresolved_issue_goes_to_researcher(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            correct = synthesis_fixture.model_draft(candidate, markdown)
            issue = dict(severity="critical", target="draft", problem="预测性质不清楚",
                         evidence="原文为预测", suggestion="恢复预计措辞")
            def model(prompt, data, *, unresolved=False):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": [issue]}
                if prompt.startswith("COLLABORATION cross"):
                    self.fail("综合不应执行交叉质询")
                if prompt.startswith("COLLABORATION main"):
                    return correct
                if prompt.startswith("COLLABORATION targeted"):
                    return {"checks": {key: dict(status="unresolved" if unresolved else "resolved",
                                                reason="Source comparison") for key in data["issues"]}, "regressions": []}
                if "previous_draft" in data:
                    return {}
                draft = synthesis_fixture.model_draft(candidate, markdown)
                for block in draft["blocks"]:
                    for claim in block["claims"]:
                        claim["text"] = claim["text"].replace("预计", "记录")
                return draft
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review")
            app.publish(folder, state, None)
            self.assertIn("2026", (folder / "output/s/synthesis.md").read_text(encoding="utf-8"))
            self.assertNotIn("2027", (folder / "output/s/synthesis.md").read_text(encoding="utf-8"))
            disputed = dict(state, synth_run="disputed", phase="synthesis_queued", history=[])
            app.synthesis_job(folder, disputed, lambda p, d: model(p, d, unresolved=True))
            self.assertEqual(disputed["phase"], "draft_review")
            self.assertFalse((folder / "output/disputed").exists())
            candidate = app.read(folder / "output/.synthesize-disputed/candidate.json")
            self.assertTrue(any(text.endswith("draft：预测性质不清楚") for text in candidate["limitations"]))
            app.publish(folder, disputed, None)
            published = app.read(folder / "output/disputed/synthesis.json")
            self.assertEqual(published["review"]["unresolved"], ["【意见 1】draft：预测性质不清楚"])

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
        refs = app.reference_rows({"units": [{"evidence_ids": list(rows)}]}, rows, {source: book})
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
        reference, = app.reference_rows({"units": [{"evidence_ids": list(rows)}]}, rows, {source: standalone})
        self.assertEqual(sorted(reference["evidence_ids"]), ["P", "W"])
        # Dates agreeing at their shared precision identify the same work.
        rows["W"] = dict(rows["W"], publication_date="2026-10-15")
        reference, = app.reference_rows({"units": [{"evidence_ids": list(rows)}]}, rows, {source: standalone})
        self.assertEqual(reference["date"], "2026-10")
        rows["W"] = dict(rows["W"], publication_date="2026-09")
        self.assertEqual(len(app.reference_rows({"units": [{"evidence_ids": list(rows)}]}, rows, {source: standalone})), 2)
        # Releases of a recurring report keep their own entries under a year-only upload.
        yearly = deepcopy(standalone)
        yearly["fields"]["date"]["value"] = "2026"
        editions = {"O": dict(rows["W"], id="O", publication_date="2026-10"),
                    "N": dict(rows["W"], id="N", publication_date="2026-11"), "P": rows["P"]}
        refs = app.reference_rows({"units": [{"evidence_ids": list(editions)}]}, editions, {source: yearly})
        self.assertEqual(sorted((r["date"], tuple(r["evidence_ids"])) for r in refs),
                         [("2026", ("P",)), ("2026-10", ("O",)), ("2026-11", ("N",))])
        # Two uploads quoting the same dated report share one entry; each atom keeps its own source.
        other = "sources/another.docx"
        quoted = {"W": rows["W"] | {"publication_date": "2026-10"},
                  "X": dict(rows["W"], id="X", source=other, publication_date="2026-10")}
        books = {source: book, other: {"fields": {"title": {"value": "另一份汇编", "source": "用户确认"}}}}
        reference, = app.reference_rows({"units": [{"evidence_ids": list(quoted)}]}, quoted, books)
        self.assertEqual((reference["evidence_ids"], reference["title"]), (["W", "X"], "宏观经济与贫困展望"))
        self.assertEqual(reference["provenance"].count("汇编内报告"), 1)

    def test_initialization_defers_parse_until_retrieve(self):
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.txt", b"Report")], False)
            state = app.read_project(folder)
            with patch.object(app.ingest, "parse_document", side_effect=AssertionError("Premature parse")):
                app.bibliography(folder, state, lambda *_: {"fields": {}})
            self.assertEqual(app.retrieve.plan(folder, "first")["metrics"]["parsed"], 1)
            with patch.object(app.ingest, "parse_document", side_effect=AssertionError("Unexpected reparse")):
                self.assertEqual(app.retrieve.plan(folder, "cached")["metrics"]["parse_reused"], 1)

    def test_clean_batch_needs_only_extraction_and_direct_review(self):
        fixture = atoms_fixture.AtomWorkflow()
        calls = []
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.txt", b"Oil output increased.")], False)
            state = app.read_project(folder)
            def model(prompt, data):
                calls.append(prompt)
                self.assertFalse(prompt.startswith("COLLABORATION"))
                if "extraction pass" not in prompt:
                    self.assertIn("first", data)
                return fixture.extraction(prompt, data)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            self.assertEqual(len(calls), 2)
            self.assertEqual(sum("extraction pass" in p for p in calls), 1)
            self.assertFalse(list((folder / "checkpoints" / "catalog").rglob("draft.json")))

    def test_unmapped_numbers_block_if_direct_review_misses_them(self):
        fixture = atoms_fixture.AtomWorkflow()
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Research", [("report.txt", b"Oil output increased 4%.")], False)
            state = app.read_project(folder)
            def model(prompt, data):
                if "extraction pass" in prompt:
                    return {"evidence": [], "reasons": {row["chunk_id"]: "No claim extracted" for row in data["target"]}}
                self.assertTrue(data["numeric_tokens"])
                return fixture.extraction(prompt, data)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            with self.assertRaisesRegex(ValueError, "待解决原文块"):
                app.retrieve_job(folder, state, model)
            self.assertFalse((folder / "output" / "catalog").exists())

    def test_synthesis_audit_records_actual_call_counts_by_category(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            def model(prompt, data, **options):
                return {"issues": []} if prompt.startswith("COLLABORATION independent") else draft
            progress = app.JobProgress()
            generate = progress.counted(model, phase="synthesis_queued")
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, generate)
            app.synthesize.finish(folder, "s")
            audit = app.common.unseal(app.read(folder / "output/s/synthesis.json"))["audit"]
            self.assertEqual(audit["model_calls"], 2)
            self.assertEqual(audit["model_call_counts"], {"draft": 1, "review": 1})
            self.assertEqual(audit["reused_steps"], 0)

    def test_structural_synthesis_error_is_repaired_before_agent_review(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books)
            calls = []
            candidate, markdown = synthesis_fixture.candidate(evidence)
            valid = synthesis_fixture.model_draft(candidate, markdown)
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls.append("review")
                    return {"issues": []}
                if prompt.startswith("Repair only the supplied failing blocks"):
                    calls.append("repair")
                    self.assertEqual([row["index"] for row in data["failing_blocks"]], [0])
                    self.assertIn("invalid draft block kind", data["failing_blocks"][0]["errors"][0])
                    return {"replacements": [{"index": 0, "block": valid["blocks"][0]}],
                            "additions": [{"after": 0, "block": valid["blocks"][1]}]}
                calls.append("bad")
                draft = dict(valid)
                draft["blocks"] = [{"kind": "invalid"}]
                return draft
            with patch.object(app.synthesize, "render_publication", side_effect=AssertionError("premature rendering")):
                app.synthesis_job(folder, state, model)
            self.assertEqual(calls, ["bad", "repair", "review"])
            self.assertEqual(state["phase"], "draft_review")

    def test_table_repair_keeps_evidence_out_of_data_columns(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books)
            candidate, markdown = synthesis_fixture.candidate(evidence)
            valid = synthesis_fixture.model_draft(candidate, markdown)
            rows = [dict(cells=["来源记录", claim["text"]], evidence_ids=claim["evidence_ids"]) for claim in valid["blocks"][0]["claims"]]
            table = dict(kind="table", headers=["来源", "内容"], rows=rows)
            invalid = dict(table, rows=[[*row["cells"], row["evidence_ids"]] for row in rows])
            calls = []

            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls.append("review")
                    self.assertEqual(data["draft"]["blocks"][0], table)
                    self.assertEqual(data["draft"]["blocks"][1:], valid["blocks"][1:])
                    return {"issues": []}
                if prompt.startswith("Repair only the supplied failing blocks"):
                    calls.append("repair")
                    self.assertEqual([row["index"] for row in data["failing_blocks"]], [0])
                    self.assertIn("invalid table row", data["failing_blocks"][0]["errors"][0])
                    self.assertIn(app.collaboration.SYNTHESIS_BLOCK_RULE, prompt)
                    self.assertIn('"cells":["机构A","6.5%"]', prompt)
                    return {"replacements": [{"index": 0, "block": table}]}
                calls.append("draft")
                return dict(valid, blocks=[invalid, *valid["blocks"][1:]])

            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, ["draft", "repair", "review"])
            self.assertEqual(state["phase"], "draft_review")

    def test_related_sentences_reach_semantic_review_without_format_repair(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books)
            candidate, markdown = synthesis_fixture.candidate(evidence)
            valid = synthesis_fixture.model_draft(candidate, markdown)
            first, second = valid["blocks"]
            valid["blocks"] = [dict(kind="heading", level=2, text="预测"), first,
                               dict(kind="heading", level=2, text="增长动力"), second]
            original = second["claims"][0]["text"].rstrip("。")
            linked = dict(second, claims=[dict(second["claims"][0], text=original+"；"+original),
                                         *second["claims"][1:]])
            valid["blocks"][3] = linked
            calls = []

            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls.append("review")
                    self.assertEqual(data["draft"]["blocks"], valid["blocks"])
                    return {"issues": []}
                self.assertNotIn("previous_draft", data)
                calls.append("draft")
                return valid

            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, ["draft", "review"])
            self.assertEqual(state["phase"], "draft_review")

    def test_invalid_targeted_repair_is_not_cached(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books)
            candidate, markdown = synthesis_fixture.candidate(evidence)
            valid = synthesis_fixture.model_draft(candidate, markdown)
            calls = Counter()
            allow_repair = False

            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls["review"] += 1
                    return {"issues": []}
                if prompt.startswith("Repair only the supplied failing blocks"):
                    calls["repair"] += 1
                    self.assertEqual([row["index"] for row in data["failing_blocks"]], [0])
                    if not allow_repair:
                        return {"replacements": []}
                    return {"replacements": [{"index": 0, "block": valid["blocks"][0]}],
                            "additions": [{"after": 0, "block": valid["blocks"][1]}]}
                calls["draft"] += 1
                return dict(valid, blocks=[{"kind": "invalid"}])

            with self.assertRaisesRegex(ValueError, "定向修复响应无效"):
                app.synthesis_job(folder, state, model)
            repairs = folder / "checkpoints" / "s" / "repairs"
            self.assertEqual(list(repairs.glob("*.json")), [])
            self.assertEqual(calls, {"draft": 1, "repair": 2})
            allow_repair = True
            app.synthesis_job(folder, state, model)
            self.assertEqual(len(list(repairs.glob("*.json"))), 1)
            self.assertEqual(calls, {"draft": 1, "repair": 3, "review": 1})
            self.assertEqual(state["phase"], "draft_review")

    def test_duplicate_important_evidence_is_normalized_before_validation(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            first = next(iter(evidence))
            unknown = "E" + "a" * 24
            draft["important_evidence"] = [first, first, unknown, *draft["important_evidence"]]
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            _, _, _, importance, _ = app.validate_draft(
                draft, evidence, synthesis_fixture.TASK, books)
            self.assertEqual(len(importance), len(set(importance)))
            self.assertIn(first, importance)
            self.assertNotIn(unknown, importance)

    def test_targeted_repair_inserts_several_added_blocks_at_their_stated_positions(self):
        para = lambda text: {"kind": "paragraph", "claims": [{"text": text, "evidence_ids": []}]}
        draft = {"blocks": [para("甲"), para("乙")]}
        defect = app.SynthesisDefect("fix", missing=["E1"])
        response = {"additions": [{"after": 1, "block": para("丙")}, {"after": 0, "block": para("丁")},
                                  {"after": 0, "block": para("戊")}]}
        with TemporaryDirectory() as temp:
            repaired = app.targeted_repair(lambda prompt, payload: response, Path(temp), draft, defect,
                                           {"E1": dict(summary="补充")},
                                           synthesis_fixture.TASK, section_title="测试", attempt=0)
        self.assertEqual([block["claims"][0]["text"] for block in repaired["blocks"]],
                         ["甲", "丁", "戊", "乙", "丙"])

    def test_repeated_or_empty_limitations_are_normalized_and_a_non_list_is_a_located_defect(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            candidate, markdown = synthesis_fixture.candidate(evidence)
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            draft = synthesis_fixture.model_draft(candidate, markdown)
            draft["limitations"] = ["资料范围有限", "资料范围有限", ""]
            *_, limitations = app.validate_draft(draft, evidence, synthesis_fixture.TASK, books)
            self.assertEqual(limitations.count("资料范围有限"), 1)
            self.assertNotIn("", limitations)
            draft["limitations"] = "资料范围有限"
            with self.assertRaises(app.SynthesisDefect):
                app.validate_draft(draft, evidence, synthesis_fixture.TASK, books)

    def test_stored_draft_regenerates_with_feedback_when_limitations_is_not_a_list(self):
        replies = [{"blocks": [], "limitations": "不是列表"}, {"blocks": [], "limitations": []}]
        feedback = []

        def generate(prompt, payload):
            feedback.append(payload["validation_feedback"])
            return replies.pop(0)

        with TemporaryDirectory() as temp:
            response = app.stored_draft(generate, Path(temp), "x", {}, {"blocks": "list"})
        self.assertEqual(response["limitations"], [])
        self.assertIn("limitations must be a list", feedback[1])

    def test_heading_without_content_is_located_to_its_heading_block(self):
        draft = {"blocks": [{"kind": "heading", "level": 2, "text": "石油增产"}]}
        defect = app.locate_defect(ValueError("heading without content: 一、石油增产"),
                                   draft, synthesis_fixture.TASK)
        self.assertEqual(set(defect.blocks), {0})

    def test_targeted_repair_supplies_evidence_that_contains_the_missing_number(self):
        evidence = {
            "E1": dict(id="E1", quote="非石油经济增长4.7%。", summary="增长4.7%", source="a.docx"),
            "E2": dict(id="E2", quote="实际GDP增长5.0%。", summary="增长5.0%", source="a.docx"),
        }
        support = app.repair_support(
            evidence, ["S001: unsupported numbers in cited sentence: 4.7"], {"E2"})
        self.assertEqual(set(support), {"E1"})
        self.assertEqual(app.repair_support(
            evidence, ["S001: unsupported numbers in cited sentence: 9.9"], {"E1", "E2"}), {})

    def test_joint_comparison_preserved_in_body_and_abstract(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            refs = [eid for claim in draft["blocks"][0]["claims"] for eid in claim["evidence_ids"]]
            text = "机构A和机构B分别预计增长6.5%和7.2%"
            draft["blocks"][0]["claims"] = [dict(text=text, evidence_ids=refs)]
            draft["abstract"] = [dict(text=text, evidence_ids=refs)]
            calls = []
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls.append("review")
                    self.assertEqual(data["draft"], draft)
                    return {"issues": []}
                calls.append("draft")
                self.assertNotIn("previous_draft", data)
                return draft
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, ["draft", "review"])
            app.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")

    def test_generated_markers_and_citations_are_program_owned(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books)
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            calls = []
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls.append("review")
                    self.assertEqual(data["draft"], draft)
                    return {"issues": []}
                calls.append("draft")
                self.assertNotIn("<!-- P001 -->", prompt)
                return draft
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, ["draft", "review"])
            self.assertEqual(state["phase"], "draft_review")
            _, work = app.common.run_paths(folder, "s", "synthesize")
            self.assertEqual((work / "candidate.md").read_text(encoding="utf-8"), markdown)

    def test_unsupported_comparison_is_corrected_before_semantic_review(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            candidate, markdown = synthesis_fixture.candidate(evidence)
            correct = synthesis_fixture.model_draft(candidate, markdown)
            figures = {str(row["value"]): eid for eid, row in evidence.items() if row["value"] is not None}
            bad = dict(correct, abstract=[dict(text="两机构均预测增长8%", evidence_ids=[figures["6.5"], figures["7.2"]])])
            calls = []
            def model(prompt, data):
                if prompt.startswith("Repair only the abstract"):
                    calls.append("repair")
                    self.assertIn("unsupported numbers", data["validation_feedback"])
                    return {"abstract": correct["abstract"]}
                if prompt.startswith("COLLABORATION independent"):
                    calls.append("review")
                    self.assertEqual(data["draft"]["abstract"], correct["abstract"])
                    return {"issues": []}
                calls.append("draft")
                return bad
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, ["draft", "repair", "review"])
            app.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")

    def test_synthesis_review_receives_only_actual_omissions(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            stale = next(eid for eid, row in candidate["dispositions"].items() if row["status"] != "omitted")
            draft["omissions"][stale] = "stale reason for an included atom"
            for block in draft["blocks"]:
                if block.get("kind") == "paragraph":
                    block["note"] = None
                    for claim in block["claims"]:
                        claim["note"] = None
            calls = []
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls.append("review")
                    self.assertNotIn(stale, data["draft"]["omissions"])
                    for block in data["draft"]["blocks"]:
                        if block.get("kind") == "paragraph":
                            self.assertNotIn("note", block)
                            self.assertTrue(all("note" not in claim for claim in block["claims"]))
                    return {"issues": []}
                calls.append("draft")
                return draft
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, ["draft", "review"])
            self.assertEqual(state["phase"], "draft_review")

    def test_missing_omission_reasons_are_program_generated_against_actual_body(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            draft["blocks"].pop()
            draft.pop("omissions")
            _, _, used = app.synthesize.compile_body(draft, evidence, synthesis_fixture.TASK)
            draft["important_evidence"] = sorted(used)
            omitted = set(evidence) - set(used)
            self.assertTrue(omitted)
            calls = []
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls.append("review")
                    self.assertEqual(set(data["draft"]["omissions"]), omitted)
                    self.assertTrue(all(reason in {
                        app.OMISSION_UNWRITTEN[True], app.OMISSION_COVERED[True]}
                        for reason in data["draft"]["omissions"].values()))
                    return {"issues": []}
                self.assertNotIn("previous_draft", data)
                calls.append("draft")
                return draft
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, ["draft", "review"])
            result = app.read(folder / "output/.synthesize-s/candidate.json")
            self.assertEqual({eid for eid, row in result["dispositions"].items()
                              if row["status"] == "omitted"}, omitted)
            self.assertTrue(all(row["reason"] in {app.OMISSION_UNWRITTEN[True], app.OMISSION_COVERED[True]}
                                for row in result["dispositions"].values()
                                if row["status"] == "omitted"))

    def required_omission_run(self, repaired, *, required=True):
        """The first draft omits a declared important paragraph; `required` makes the omitted items program-required."""
        with TemporaryDirectory() as temp, patch.object(
                app.synthesize, "required_importance", (lambda row: True) if required else app.synthesize.required_importance):
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            full = synthesis_fixture.model_draft(candidate, markdown)
            partial = dict(full, blocks=full["blocks"][:1], omissions={})
            _, _, used = app.synthesize.compile_body(partial, evidence, synthesis_fixture.TASK)
            partial["important_evidence"] = sorted(evidence)
            omitted = set(evidence) - set(used)
            calls, feedback = [], []
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls.append("review")
                    return {"issues": []}
                if prompt.startswith("Repair only the supplied failing blocks"):
                    calls.append("repair")
                    feedback.append(set(data.get("missing_important_evidence", {})))
                    return repaired(full, partial, data)
                calls.append("draft")
                return partial
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, model)
            return app.read(folder / "output/.synthesize-s/candidate.json"), evidence, omitted, calls, feedback

    def test_declared_important_omission_is_corrected_into_body(self):
        def repaired(full, partial, data):
            return {"additions": [{"after": len(partial["blocks"]) - 1, "block": block}
                                  for block in full["blocks"][len(partial["blocks"]):]]}
        result, _, omitted, calls, feedback = self.required_omission_run(repaired)
        self.assertEqual(calls, ["draft", "repair", "review"])
        self.assertTrue(all(eid in feedback[0] for eid in omitted))
        self.assertTrue(all(row["status"] == "included" for row in result["dispositions"].values()))

    def test_self_reported_omission_is_a_suggestion_disclosed_without_a_repair_call(self):
        result, evidence, omitted, calls, _ = self.required_omission_run(
            lambda full, partial, data: self.fail("a self-reported item must not start a repair"), required=False)
        self.assertEqual(calls, ["draft", "review"])
        for eid in omitted:
            if app.synthesize.required_importance(evidence[eid]):
                continue  # the fixture's own direct forecasts stay program-required
            reason = app.SUGGESTED_OMISSION[True] + app.OMISSION_UNWRITTEN[True]
            self.assertEqual(result["dispositions"][eid], {"status": "omitted", "important": True, "reason": reason})
            self.assertIn(app.synthesize.omission_notice(evidence[eid], reason, True), result["limitations"])

    def test_uncorrected_required_omission_is_disclosed_and_counted(self):
        result, evidence, omitted, calls, _ = self.required_omission_run(
            lambda full, partial, data: {"additions": []})
        # The bounded repair cannot add the item; the omission is disclosed rather than hidden.
        self.assertEqual(calls, ["draft", "repair", "review"])  # an empty answer to a nothing-failed request is not retried
        for eid in omitted:
            reason = app.UNRESOLVED_OMISSION[True] + app.OMISSION_UNWRITTEN[True]
            self.assertEqual(result["dispositions"][eid], {"status": "omitted", "important": True, "reason": reason})
            self.assertIn(app.synthesize.omission_notice(evidence[eid], reason, True),
                          result["limitations"])

    def test_failed_omission_repair_keeps_draft_with_disclosure(self):
        # A repair response with no usable blocks is disclosed after the bounded attempt.
        result, evidence, omitted, calls, _ = self.required_omission_run(lambda full, partial, data: {})
        self.assertEqual(calls, ["draft", "repair", "review"])  # an empty answer to a nothing-failed request is not retried
        for eid in omitted:
            self.assertEqual(result["dispositions"][eid]["status"], "omitted")
            self.assertIn(app.synthesize.omission_notice(
                evidence[eid], app.UNRESOLVED_OMISSION[True] + app.OMISSION_UNWRITTEN[True], True),
                          result["limitations"])

    def test_model_cannot_carry_forward_program_disclosures(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            stale = [app.collaboration.OPEN_PREFIX + "第8段：三者合计约43.0%",
                     app.synthesize.omission_notice(next(iter(evidence.values())), "旧稿遗漏", True)]
            draft["limitations"] = [*draft["limitations"], *stale]
            def model(prompt, data):
                return {"issues": []} if prompt.startswith("COLLABORATION independent") else draft
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, model)
            result = app.read(folder / "output/.synthesize-s/candidate.json")
            self.assertFalse(set(stale) & set(result["limitations"]))
            self.assertIn("合成测试数据，非真实经济数据。", result["limitations"])

    def test_paragraph_context_joins_same_paragraph_quotes_in_source_order(self):
        row = dict(source="s.docx", location="body/74")
        first = "IMF预计，阿联酋经济将在2026年收缩3.9%后，于2027年恢复7.7%的增长。"
        evidence = {
            "a": dict(row, quote="其预测建立在霍尔木兹海峡2027年3月开始恢复通航的假设之上。", quote_start=len(first)),
            "b": dict(row, quote=first, quote_start=0),
            "c": dict(row, quote="IMF预计，阿联酋经济将在2026年收缩3.9%后", quote_start=0),
            "d": dict(row, quote="随着能源价格回落", quote_start=200),
            "e": dict(source="s.docx", location="body/75", quote="单独一句。", quote_start=0)}
        context = app.source_paragraphs(evidence)
        self.assertEqual(context, {"s.docx#body/74": evidence["b"]["quote"] + evidence["a"]["quote"]
                                   + "……" + evidence["d"]["quote"]})
        self.assertEqual(app.source_paragraphs(evidence, {"s.docx#body/75"}), {})

    def test_paragraph_context_reads_table_row_with_its_header_anchor(self):
        header = "| 行业 | 实际增速 | 名义增速 | 实际增加值 | GDP占比 |"
        row = "| 房地产业 | -2.5% | 5.4% | 558 | 11.8% |"
        atom = dict(source="s.docx", location="image 1/chars 1-231", chunk_id="CH1", quote=row,
                    quote_start=len(header) + 1, relation_anchors=[
                        dict(chunk_id="CH1", quote=header, quote_start=0),
                        dict(chunk_id="CH0", quote="迪拜统计局：2026年上半年", quote_start=0)])
        # Only the same-chunk header joins the paragraph; another chunk's heading anchor does not.
        self.assertEqual(app.source_paragraphs({"a": atom}), {"s.docx#image 1/chars 1-231": header + "……" + row})
        self.assertIn("relation_anchors", app.OMISSION_FIELDS)
        self.assertEqual(app.synthesis_evidence_view(atom)["relation_anchors"], atom["relation_anchors"])

    def test_stale_limitations_are_removed_against_final_body(self):
        limitations = ["材料未覆盖财政赤字与政府债务。", "迪拜数据不能等同于全国。"]
        def model(prompt, data):
            self.assertTrue(prompt.startswith("Check the supplied editable limitations"))
            self.assertEqual(data["limitations"], {"1": limitations[0], "2": limitations[1]})
            return {"stale": {"1": {"kind": "contradicted", "reason": "正文写明一季度赤字0.7%与债务率22.8%"}}}
        with TemporaryDirectory() as temp:
            path = Path(temp) / "limitations.json"
            body = ["一季度财政赤字占GDP的0.7%。", "政府合并债务率为22.8%。"]
            self.assertEqual(app.current_limitations(limitations, body, model, path), limitations[1:])
            # The checkpoint is reused without another model call.
            self.assertEqual(app.current_limitations(limitations, body, None, path), limitations[1:])

    def test_synthesis_invalid_json_resumes_review_only(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            calls = Counter()
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls["review"] += 1
                    if calls["review"] == 1:
                        raise app.host.InvalidModelOutput("malformed JSON")
                    self.assertIn("malformed JSON", data["validation_feedback"])
                    return {"issues": [dict(severity="major", target="limitations", block=0, claim=0, problem="Missing scope",
                        evidence="Fixture", suggestion="Specify scope")]}
                if prompt.startswith("COLLABORATION main"):
                    calls["repair"] += 1
                    return sentence_patch(draft)
                if prompt.startswith("COLLABORATION targeted"):
                    calls["verify"] += 1
                    return {"checks": {"A1": {"status": "resolved", "reason": "Source confirmed"}},
                            "regressions": []}
                calls["draft"] += 1
                return draft
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, Counter(draft=1, review=2, repair=1, verify=1))
            self.assertEqual(state["phase"], "draft_review")

    def test_incomplete_synthesis_unit_rejected_and_only_repair_retried(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            calls = Counter()
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls["review"] += 1
                    self.assertIn("Report findings only", prompt)
                    self.assertNotIn("模型输出契约", data["task"])
                    return {"issues": [dict(severity="major", target="blocks", block=0, claim=0, problem="Scope",
                                             evidence="Fixture", suggestion="Preserve text")]}
                if prompt.startswith("COLLABORATION main"):
                    calls["repair"] += 1
                    if calls["repair"] == 1:
                        return {"blocks": draft["blocks"]}
                    self.assertIn("patches", data["validation_feedback"])
                    return sentence_patch(draft)
                if prompt.startswith("COLLABORATION targeted"):
                    calls["verify"] += 1
                    self.assertEqual(data["focus"]["blocks"][0]["claims"][0]["text"], draft["blocks"][0]["claims"][0]["text"])
                    return {"checks": {"A1": {"status": "resolved", "reason": "Checked"}}, "regressions": []}
                calls["draft"] += 1
                return draft
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK, feedback=[],
                         frozen_books={row["source"]: {"fields": {}} for row in evidence.values()})
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, Counter(draft=1, review=1, repair=2, verify=1))
            self.assertEqual(state["phase"], "draft_review")

    def test_short_evidence_id_without_e_resolves_to_its_alias(self):
        # Live synthesis returned "@33" for "@E33" in an evidence_ids list.
        eid = "E" + "a" * 24
        result = app.compact_synthesis_call("Write", {"evidence": {eid: {"summary": "s"}}},
                                            generate=lambda _prompt, _data: {"evidence_ids": ["@1"], "text": "@1 kept"})
        self.assertEqual(result, {"evidence_ids": [eid], "text": "@1 kept"})

    def test_initial_draft_without_important_evidence_uses_cited_evidence(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            draft.pop("important_evidence")
            calls = Counter()
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls["review"] += 1
                    return {"issues": []}
                calls["draft"] += 1
                return draft
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls["draft"], 1)
            self.assertEqual(state["phase"], "draft_review")
            published = json.dumps(app.common.read_json(next((folder / "output").rglob("candidate.json"))),
                                   ensure_ascii=False)
            self.assertIn("初稿未标注重要证据", published)

    def test_section_request_carries_no_other_unit_evidence_ids(self):
        # Live repairs cited peer/increment IDs from other sections; the model must never see them.
        own, other = "E" + "a" * 24, "E" + "b" * 24
        payload = {"evidence": {own: {"summary": "s"}},
                   "increments": {"decisions": {own: {"relation": "supplement", "related_ids": [other, own]}}},
                   "peer_sections": [{"blocks": [{"kind": "paragraph", "claims": [
                       {"text": "peer", "evidence_ids": [other]}]}]}],
                   "verification": {"judgments": {other: {"note": "x"}}},
                   "feedback": [{"sections": [0, 1], "problem": f"Cite {own} and {other} together."}]}
        scoped = app.unit_scoped(payload, payload["evidence"])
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
        draft, *_ = app.assemble_sections({"title": "总标题", "sections": [{"title": title}]}, [section(repeated)])
        self.assertEqual([(b["level"], b["text"]) for b in draft["blocks"] if b["kind"] == "heading"],
                         [(2, title), (3, "产能")])
        distinct = [{"kind": "heading", "level": 2, "text": "产量"}, paragraph]
        draft, *_ = app.assemble_sections({"title": "总标题", "sections": [{"title": title}]}, [section(distinct)])
        self.assertEqual([(b["level"], b["text"]) for b in draft["blocks"] if b["kind"] == "heading"],
                         [(2, title), (3, "产量")])

    def test_synthesis_critical_review_only_triggers_program_scheduled_repair(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            calls = Counter()
            def model(prompt, data):
                if prompt.startswith("COLLABORATION"):
                    self.assertIn("Binding synthesis review rules:", prompt)
                    self.assertIn("unsupported claims in notes, headings or abstracts", prompt)
                if prompt.startswith("COLLABORATION independent"):
                    calls["review"] += 1
                    return {"issues": [dict(severity="critical", target="limitations", block=0, claim=0,
                        problem="Missing scope and incorrect allegation", evidence="Fixture",
                        suggestion="Correct actual defect")]}
                if prompt.startswith("COLLABORATION main"):
                    calls["repair"] += 1
                    return sentence_patch(draft)
                if prompt.startswith("COLLABORATION targeted"):
                    calls["verify"] += 1
                    return {"checks": {"A1": {"status": "resolved", "reason": "Source confirmed"}},
                            "regressions": []}
                calls["draft"] += 1
                return draft
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, Counter(draft=1, review=1, repair=1, verify=2))
            self.assertEqual(state["phase"], "draft_review")

    def test_synthesis_format_retries_do_not_consume_semantic_budget(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            calls = Counter()
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls["review"] += 1
                    if calls["review"] == 1:
                        raise app.host.InvalidModelOutput("bad review JSON")
                    return {"issues": [dict(severity="major", target="limitations", block=0, claim=0, problem="Missing scope",
                                             evidence="Fixture", suggestion="Specify scope")]}
                if prompt.startswith("COLLABORATION main"):
                    calls["verdict"] += 1
                    if calls["verdict"] == 1:
                        raise app.host.InvalidModelOutput("bad verdict JSON")
                    return sentence_patch(draft, note="模拟证据范围" + str(calls["verdict"]))
                if prompt.startswith("COLLABORATION targeted"):
                    calls["verify"] += 1
                    if calls["verify"] == 1:
                        raise app.host.InvalidModelOutput("bad verification JSON")
                    return {"checks": {"A1": {"status": "unresolved" if calls["verify"] == 2 else "resolved",
                                               "reason": "Source checked"}}, "regressions": []}
                calls["draft"] += 1
                if calls["draft"] == 1:
                    raise app.host.InvalidModelOutput("bad draft JSON")
                return draft
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books)
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, Counter(draft=2, review=2, verdict=3, verify=3))
            self.assertEqual(state["phase"], "draft_review")

    def test_synthesis_malformed_verification_resumes_only_failed_reviewer(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            draft = synthesis_fixture.model_draft(candidate, markdown)
            calls = Counter()
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    calls["review"] += 1
                    return {"issues": [dict(severity="critical", target="limitations", block=0, claim=0, problem="Missing scope",
                        evidence="Fixture", suggestion="Specify scope")]}
                if prompt.startswith("COLLABORATION main"):
                    calls["repair"] += 1
                    return sentence_patch(draft)
                if prompt.startswith("COLLABORATION targeted"):
                    role = "B" if prompt.startswith("COLLABORATION targeted verification. " + app.collaboration.ROLES["B"]) else "A"
                    calls[role] += 1
                    checks = {"A1": {"status": "resolved", "reason": "Scope specified"}}
                    if role == "B" and calls[role] == 1:
                        checks["A2"] = {"status": "resolved", "reason": "Unknown ID"}
                    return {"checks": checks, "regressions": []}
                calls["draft"] += 1
                return draft
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, Counter(draft=1, review=1, repair=1, A=1, B=2))
            self.assertEqual(state["phase"], "draft_review")

    def test_explicit_output_limit_splits_and_checkpoints_only_pending_blocks(self):
        chunks = [{"chunk_id": str(i)} for i in range(4)]
        calls, snapshots = [], []
        def evaluate(pending, done, errors, attempt):
            ids = [row["chunk_id"] for row in pending]
            calls.append(ids)
            if len(ids) > 2:
                raise app.host.OutputTruncated("output limit")
            return {cid: cid for cid in ids}
        result = app.complete_blocks(chunks, evaluate, lambda *_: None, "failed",
                                     save_partial=lambda data: snapshots.append(dict(data)))
        self.assertEqual(calls, [["0", "1", "2", "3"], ["0", "1"], ["2", "3"]])
        self.assertEqual(snapshots, [{"0": "0", "1": "1"}])
        self.assertEqual(set(result), {"0", "1", "2", "3"})
        calls.clear()
        app.complete_blocks(chunks, evaluate, lambda *_: None, "failed", accepted=snapshots[0])
        self.assertEqual(calls, [["2", "3"]])

    def test_first_pass_partial_success_is_persisted_across_interruption(self):
        fixture = atoms_fixture.AtomWorkflow()
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = atoms_fixture.staged_project("alice", "Resume", [("report.docx", atoms_fixture.word_document())], False)
            state = app.read_project(folder)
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
                app.retrieve_job(folder, state, first)
            def resumed(prompt, payload):
                if "extraction pass" in prompt:
                    self.assertFalse(completed & {row["chunk_id"] for row in payload["target"]})
                return fixture.extraction(prompt, payload)
            app.retrieve_job(folder, state, resumed)
            self.assertEqual(len(app.retrieve.read_publication(folder, "catalog")[2]), 4)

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
                patch.object(app, "ATOM_OUTPUT_TOKENS", 24 * 80):
            request = dict(run="sel",objective="Research")
            decisions, receipts = app.review_selection(Path(temp),request,app.collaboration.bounded(model),
                                                       atoms,{},app.selection_policy(None))
            self.assertEqual((peak, calls), (4, 8))
            self.assertEqual(list(decisions), list(atoms))
            app.selection.validate_receipts(receipts,decisions)

    def test_synthesis_transport_failure_resumes_completed_draft(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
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
                        raise app.host.ModelTransportError("transport unavailable")
                    return {"issues": []}
                calls["draft"] += 1
                return synthesis_fixture.model_draft(candidate, markdown)
            with self.assertRaises(app.host.ModelTransportError):
                app.synthesis_job(folder, state, model)
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, {"draft": 1, "A": 2})
            self.assertEqual(state["phase"], "draft_review")

    def test_publication_view_reuses_bytes_and_invalidates_changed_file(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            cache = {}
            with patch.object(app.retrieve, "read_publication", wraps=app.retrieve.read_publication) as read:
                first = app.publication_view(folder, "r", cache)
                self.assertIs(app.publication_view(folder, "r", cache), first)
                initial_reads = read.call_count
                self.assertEqual(initial_reads, 2)  # selection and its frozen catalog
                self.assertIs(app.publication_view(folder, "r", cache), first)
                self.assertEqual(read.call_count, initial_reads)
                path = folder / "output/r-catalog/report.html"
                path.write_bytes(path.read_bytes() + b"changed")
                with self.assertRaises(ValueError):
                    app.publication_view(folder, "r", cache)
                self.assertGreater(read.call_count, initial_reads)

    def test_synthesis_prompt_excludes_renderer_only_rules(self):
        model = app.ROOT / "skills/research-synthesize/references/model.md"
        self.assertEqual(app.SYNTHESIS, model.read_text(encoding="utf-8"))
        for key in ("abstract", "blocks", "claims", "important_evidence", "omissions", "limitations"):
            self.assertIn(key, app.SYNTHESIS)
        self.assertNotIn('"references": []', app.SYNTHESIS)
        self.assertNotIn("篇幅仅作审计统计", app.SYNTHESIS)

    def test_synthesis_capacity_depends_on_evidence_density(self):
        short = {"summary": "Oil growth", "quote": "Oil growth"}
        long = {"summary": "Oil growth " * 1000, "quote": "Oil growth " * 1000}
        self.assertTrue(app.synthesis_fits(app.synthesis_atom_cost(short) for _ in range(65)))
        self.assertFalse(app.synthesis_fits(app.synthesis_atom_cost(long) for _ in range(2)))

    def test_synthesis_capacity_counts_full_request_context(self):
        evidence = {"E" + "1" * 24: {"summary": "Oil growth", "quote": "Oil growth"}}
        payload = {"task": synthesis_fixture.TASK, "scope": "Oil", "evidence": evidence}
        with patch.object(app, "SYNTHESIS_INPUT_BYTES", 3000):
            self.assertTrue(app.synthesis_request_fits("Synthesize", payload))
            for field in ("source_context", "verification", "increments", "previous_candidate", "feedback"):
                with self.subTest(field=field):
                    self.assertFalse(app.synthesis_request_fits("Synthesize", dict(payload, **{field: "x" * 3000})))
            self.assertFalse(app.synthesis_request_fits("x" * 3000, payload))

    def test_synthesis_review_scope_does_not_repeat_full_model_schema(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books={r["source"]: {"fields": {}} for r in evidence.values()},
                         history=[])
            source = next(iter(evidence.values()))["source"]
            state["frozen_books"][source]["fields"] = {
                "title": {"value": "Original estimate", "quote": "Title: Original estimate",
                          "source": "原文", "status": "原件提取"},
                "date": {"value": "2025-04-30", "quote": "Date: 2025-04-30",
                         "source": "原文", "status": "原件提取"},
                "publisher": {"value": "Unverified", "source": "研究者录入", "status": "人工修订"},
                "author": {"value": "Unsupported", "quote": "Different author",
                           "source": "原文", "status": "原件提取"}}
            reviewed = []
            def model(prompt, payload):
                data = payload["input"] if prompt.startswith("COLLABORATION independent") else payload
                self.assertEqual(data["source_context"], {source: {
                    "title": {"value": "Original estimate", "quote": "Title: Original estimate"},
                    "date": {"value": "2025-04-30", "quote": "Date: 2025-04-30"}}})
                if prompt.startswith("COLLABORATION independent"):
                    self.assertLess(len(payload["task"]), len(app.SYNTHESIS))
                    self.assertEqual(payload["input"]["evidence"], evidence)
                    reviewed.append(True)
                    return {"issues": []}
                candidate, markdown = synthesis_fixture.candidate(payload["evidence"])
                return synthesis_fixture.model_draft(candidate, markdown)
            app.synthesis_job(folder, state, model)
            self.assertEqual(len(reviewed), 1)
            app.publish(folder, state, None)
            published = app.common.unseal(app.common.read_json(folder / "output/s/synthesis.json"))
            expected = app.synthesis_source_context(evidence, state["frozen_books"])
            self.assertEqual(published["source_context"], expected)
            request = {"task": analysis_fixture.TASK_A, "input": {
                "synthesis": {"run": "s"}, "retrieve": {"objective": "Research"}}}
            self.assertEqual(app.analysis_payload(folder, request, {}, evidence)["source_context"], expected)

    def test_outline_capacity_is_calculated_by_program(self):
        evidence = {f"E{i:024x}": {"summary": "研究事项 " + str(i), "source": "sources/a.txt"}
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
            outline = app.synthesis_outline(evidence, payload, model, path)
            self.assertGreater(len(outline["sections"]), 1)
            self.assertEqual({section["title"] for section in outline["sections"]}, {"主题"})
            self.assertEqual([i for section in outline["sections"] for i in section["items"]], list(range(474)))
            costs = [app.synthesis_atom_cost(row) for row in evidence.values()]
            self.assertTrue(all(app.synthesis_fits(costs[i] for i in section["items"])
                                for section in outline["sections"]))
            self.assertEqual(app.synthesis_outline(evidence, payload,
                lambda *_: self.fail("accepted outline must be reused"), path), outline)
        self.assertEqual(len(calls), 1)

    def test_outline_assignments_cover_every_atom_in_bounded_batches(self):
        from threading import Lock
        from time import sleep
        lock = Lock()
        active = peak = 0
        evidence = {f"E{i:024x}": {"summary": "研究事项 " + str(i), "source": "sources/a.txt"}
                    for i in range(493)}
        batches = []
        def model(prompt, data):
            nonlocal active, peak
            if prompt.startswith("Plan one coherent"):
                return {"title": "研究材料", "topics": ["第一类", "第二类"]}
            self.assertTrue(prompt.startswith("Assign each supplied atom"))
            indices = [row["index"] for row in data["atoms"]]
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
            outline = app.synthesis_outline(evidence, payload, model, path)
            self.assertGreater(len(batches), 1)
            self.assertEqual(sorted(i for batch in batches for i in batch), list(range(493)))
            self.assertGreater(peak, 1)
            self.assertLessEqual(peak, 4)
            self.assertEqual(sorted(i for section in outline["sections"] for i in section["items"]), list(range(493)))
            for section in outline["sections"]:
                self.assertEqual(len({i % 2 for i in section["items"]}), 1)
            self.assertEqual(app.synthesis_outline(evidence, payload,
                lambda *_: self.fail("accepted outline must be reused"), path), outline)

    def test_outline_keeps_one_stated_fact_in_one_topic(self):
        """A value stated in text and again in a table belongs to one section, not two."""
        def atom(summary, value=None, institution=None, period=None, indicator="实际GDP增速", geography="阿联酋"):
            return dict(summary=summary, source="sources/a.txt", value_literal=value,
                        original_institution=institution, reference_period=period, indicator=indicator, geography=geography)
        evidence = {f"E{i:024x}": row for i, row in enumerate([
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
            return {"assignments": {str(row["index"]): ("T1" if row["index"] in (0, 2, 8) else "T2") for row in data["atoms"]}}
        with TemporaryDirectory() as temp:
            outline = app.synthesis_outline(evidence, dict(task=synthesis_fixture.TASK, scope="研究事项"), model,
                                            Path(temp) / "outline.json")
        self.assertEqual([(section["title"], section["items"]) for section in outline["sections"]],
                         [("增长", [0, 1, 2, 8]), ("财政", [3, 4, 5, 6, 7])])

    def test_outline_keeps_atoms_of_one_quote_and_institution_in_one_topic(self):
        evidence = {f"E{i:024x}": dict(summary=f"摘要{i}", source="sources/a.txt", location="line 1", quote_start=0,
                                       quote=quote, original_institution=institution)
                    for i, (quote, institution) in enumerate([
            ("世界银行预计2026年增长0.5%，2027年增长5.3%。", "世界银行"),
            ("世界银行预计2026年增长0.5%，2027年增长5.3%。", "世界银行"),
            ("世界银行预计2026年增长0.5%，2027年增长5.3%。", "IMF"),
            ("另一句。", "世界银行")])}
        def model(prompt, data):
            if prompt.startswith("Plan one coherent"):
                return {"title": "研究材料", "topics": ["增长", "财政"]}
            return {"assignments": {str(row["index"]): ("T1" if row["index"] in (0, 3) else "T2") for row in data["atoms"]}}
        with TemporaryDirectory() as temp:
            outline = app.synthesis_outline(evidence, dict(task=synthesis_fixture.TASK, scope="研究事项"), model,
                                            Path(temp) / "outline.json")
        self.assertEqual([(section["title"], section["items"]) for section in outline["sections"]],
                         [("增长", [0, 1, 3]), ("财政", [2])])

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
                return {"assignments": {str(row["index"]): f'T{row["index"] // 24 + 1}' for row in data["atoms"]}}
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
            candidate, markdown = app.large_synthesis(synthesis_fixture.TASK, evidence,
                {"sources/a.txt": {"fields": {}}}, "Synthesize all evidence",
                {"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": evidence, "feedback": []},
                app.collaboration.bounded(model), Path(temp))
            self.assertEqual(set(candidate["dispositions"]), set(evidence))
            self.assertEqual(len(candidate["units"]), 70)
            self.assertEqual(calls, {"outline": 1, "section": 3, "audit": 1, "abstract": 1})
            self.assertEqual(peak, 3)
            self.assertEqual(len(app.synthesize.parse_document(markdown, zh=True)["tree"]), 4)

    def test_assembled_body_never_aliases_section_drafts(self):
        block = {"kind": "paragraph", "claims": [{"text": "机构A陈述。", "evidence_ids": ["E" + "0" * 24]}]}
        section = dict(candidate=dict(paragraphs=[{"id": "P001"}], dispositions={}),
                       draft=dict(title="第一组", blocks=[block], important_evidence=[], omissions={},
                                  limitations=[]))
        outline = dict(title="研究材料", sections=[dict(title="第一组")])
        draft, *_ = app.assemble_sections(outline, [section])
        draft["blocks"][1]["claims"][0]["evidence_ids"].append("E" + "1" * 24)
        self.assertEqual(section["draft"]["blocks"][0]["claims"][0]["evidence_ids"], ["E" + "0" * 24])

    def run_merged_repeat(self, *, always, same_title=False, mixed=False, repair_response=None):
        ids = [f"E{i:024x}" for i in range(4)]
        evidence = {eid: dict(id=eid, source="sources/a.txt", location=f"line {i}",
                    quote=f"机构A关于研究事项 {i} 的来源陈述。", summary=f"机构A关于研究事项 {i} 的来源陈述。",
                    original_institution="机构A", value=None, information_type="分析解释")
                    for i, eid in enumerate(ids)}
        calls = Counter()
        real_validate = app.synthesize.validate_sections
        raised = []

        def validate(document, paragraphs, units, rows, *, body_only=False):
            if not body_only and (always or not raised):
                raised.append(True)
                raise ValueError("repeated quantitative fact across sections: 一、早先主题 / "
                                 + ("一、同一主题" if same_title else "二、第二组判断") + f" (S003, {ids[2]})")
            return real_validate(document, paragraphs, units, rows, body_only=body_only)

        def model(prompt, data):
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": []}
            if prompt.startswith("Plan one coherent"):
                return dict(title="研究材料", topics=["第一组判断", "第二组判断"])
            if prompt.startswith("Assign each supplied atom"):
                return {"assignments": {str(row["index"]): f'T{row["index"] // 2 + 1}' for row in data["atoms"]}}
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

        outlines = patch.object(app, "synthesis_outline", lambda *args: dict(title="研究材料", sections=[
            dict(title="同一主题", items=[0, 1]), dict(title="同一主题", items=[2, 3])])) if same_title             else patch.dict(os.environ)
        with TemporaryDirectory() as temp, outlines, patch.object(app.synthesize, "validate_sections", validate):
            result = app.large_synthesis(synthesis_fixture.TASK, evidence,
                {"sources/a.txt": {"fields": {}}}, "Synthesize all evidence",
                {"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": evidence, "feedback": []},
                app.collaboration.bounded(model), Path(temp))
        return result, calls, ids

    def test_merged_repeated_fact_is_removed_once_by_program_from_the_later_section(self):
        (candidate, markdown), calls, ids = self.run_merged_repeat(always=False)
        self.assertEqual(calls, {"section": 2})  # no model call repairs the repeat
        self.assertEqual(set(candidate["dispositions"]), set(ids))
        self.assertNotIn(ids[2], {eid for unit in candidate["units"] for eid in unit["evidence_ids"]})
        self.assertEqual(candidate["dispositions"][ids[2]]["status"], "omitted")

    def test_merged_repeat_in_a_later_capacity_split_section_of_the_same_title_is_removed(self):
        (candidate, markdown), calls, ids = self.run_merged_repeat(always=False, same_title=True)
        self.assertEqual(calls, {"section": 2})
        self.assertEqual(candidate["dispositions"][ids[2]]["status"], "omitted")
        self.assertNotIn(ids[2], {eid for unit in candidate["units"] for eid in unit["evidence_ids"]})

    def test_merged_repeated_fact_that_survives_the_single_repair_stays_blocked(self):
        with self.assertRaisesRegex(ValueError, "repeated quantitative fact across sections"):
            self.run_merged_repeat(always=True)

    def test_merged_repeat_patch_preserves_unique_evidence_in_the_same_sentence(self):
        (candidate, _), calls, ids = self.run_merged_repeat(always=False, mixed=True)
        self.assertEqual(calls, {"section": 2, "repair": 1})
        self.assertEqual(candidate["dispositions"][ids[2]]["status"], "omitted")
        self.assertEqual(candidate["dispositions"][ids[3]]["status"], "included")

    def test_merged_repeat_rejected_patch_leaves_the_original_validation_error(self):
        requests = []

        def rejected(block, evidence, ids):
            requests.append(block)
            return {"patches": []}

        with self.assertRaisesRegex(ValueError, "^repeated quantitative fact across sections:"):
            self.run_merged_repeat(always=True, mixed=True, repair_response=rejected)
        self.assertEqual(requests, [0, 0])

    def test_merged_repeat_patch_that_loses_unique_evidence_leaves_the_original_validation_error(self):
        def loses_unique(block, evidence, ids):
            return {"patches": [dict(block=block, claim=0, text=evidence[ids[2]]["quote"],
                                     evidence_ids=[ids[2]])]}

        with self.assertRaisesRegex(ValueError, "^repeated quantitative fact across sections:"):
            self.run_merged_repeat(always=True, mixed=True, repair_response=loses_unique)

    def test_merged_repeat_patch_that_fails_validation_leaves_the_original_error(self):
        def unsupported(block, evidence, ids):
            return {"patches": [dict(block=block, claim=0, text="机构A预计增长999%。",
                                     evidence_ids=[ids[3]])]}

        with self.assertRaisesRegex(ValueError, "^repeated quantitative fact across sections:"):
            self.run_merged_repeat(always=True, mixed=True, repair_response=unsupported)

    def test_merged_repeat_repair_propagates_a_model_quota_error(self):
        def quota_error(block, evidence, ids):
            raise app.host.ModelQuotaError("quota exhausted")

        with self.assertRaisesRegex(app.host.ModelQuotaError, "quota exhausted"):
            self.run_merged_repeat(always=False, mixed=True, repair_response=quota_error)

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
                return {"assignments": {str(row["index"]): f'T{row["index"] // 2 + 1}' for row in data["atoms"]}}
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
            candidate, markdown = app.large_synthesis(synthesis_fixture.TASK, evidence,
                {"sources/a.txt": {"fields": {}}}, "Synthesize all evidence",
                {"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": evidence, "feedback": []},
                app.collaboration.bounded(model), Path(temp))
        self.assertEqual(calls, {"section": 2, "repair": 1})
        self.assertIn("石油出口通道的具体约束", markdown)
        self.assertEqual(markdown.count("财政收支与外部缓冲的传导路径"), 1)

    def test_partitioned_synthesis_and_targeted_revision(self):
        with TemporaryDirectory() as temp, patch.object(app, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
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
                    return {"assignments": {str(row["index"]): f'T{row["index"] // 2 + 1}' for row in payload["atoms"]}}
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
            app.synthesis_job(folder, state, model)
            work = folder / "output/.synthesize-s"
            first = app.read(work / "candidate.json")
            self.assertEqual(set(first["dispositions"]), set(evidence))
            self.assertEqual(len(first["units"]), len({row["id"] for row in first["units"]}))
            self.assertIn("## 二、第二组判断", (work / "candidate.md").read_text(encoding="utf-8"))
            self.assertEqual(calls, {"outline": 1, "第一组判断": 1, "第二组判断": 1, "audit": 1, "abstract": 1})
            state.update(synth_run="rev", feedback=[dict(paragraph=first["paragraphs"][0]["id"],
                note="修订第一组", source_run="s")])
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, {"outline": 1, "第一组判断": 2, "第二组判断": 1, "audit": 2, "abstract": 2})
            app.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")

    def test_direct_revision_output_limit_uses_single_paragraph_patch(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books={r["source"]: {"fields": {}} for r in evidence.values()},
                         history=[])
            calls = Counter()

            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": []}
                if prompt.startswith("Revise exactly one mapped paragraph"):
                    calls["patch"] += 1
                    previous = payload["previous_candidate"]
                    old = previous["candidate"]
                    pid = payload["target_paragraph"]
                    draft = synthesis_fixture.model_draft(old, previous["markdown"])
                    index = next(i for i,p in enumerate(old["paragraphs"]) if p["id"] == pid)
                    self.assertIn(app.collaboration.SYNTHESIS_BLOCK_RULE, prompt)
                    rows = [dict(cells=["来源记录", claim["text"]], evidence_ids=claim["evidence_ids"]) for claim in draft["blocks"][index]["claims"]]
                    table = dict(kind="table", headers=["来源", "内容"], rows=rows)
                    return {"block": table, "abstract": draft["abstract"], "omissions": {}}
                if "previous_candidate" in payload:
                    calls["truncated"] += 1
                    raise app.host.OutputTruncated("fixture output limit")
                candidate, markdown = synthesis_fixture.candidate(payload["evidence"])
                return synthesis_fixture.model_draft(candidate, markdown)

            app.synthesis_job(folder, state, model)
            old_work = folder / "output/.synthesize-s"
            old_md = (old_work / "candidate.md").read_text(encoding="utf-8")
            old_candidate = app.read(old_work / "candidate.json")
            pid = old_candidate["paragraphs"][0]["id"]
            state.update(synth_run="rev", feedback=[dict(paragraph=pid, note="修订", source_run="s")])
            app.synthesis_job(folder, state, model)
            new_work = folder / "output/.synthesize-rev"
            new_md = (new_work / "candidate.md").read_text(encoding="utf-8")
            before = app.synthesize.parse_document(old_md, zh=True)["blocks"]
            after = app.synthesize.parse_document(new_md, zh=True)["blocks"]
            self.assertEqual(after[pid]["kind"], "table")
            self.assertEqual({k:v for k,v in before.items() if k != pid},
                             {k:v for k,v in after.items() if k != pid})
            self.assertEqual(calls, {"truncated": 1, "patch": 1})
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, {"truncated": 1, "patch": 1})
            app.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")

    def test_paragraph_revision_discloses_newly_omitted_important_evidence(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books={r["source"]: {"fields": {}} for r in evidence.values()},
                         history=[])
            dropped = []

            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": []}
                if prompt.startswith("Revise exactly one mapped paragraph"):
                    previous = payload["previous_candidate"]
                    old = previous["candidate"]
                    draft = synthesis_fixture.model_draft(old, previous["markdown"])
                    index = next(i for i, p in enumerate(old["paragraphs"]) if p["id"] == payload["target_paragraph"])
                    claims = draft["blocks"][index]["claims"]
                    dropped[:] = [eid for claim in claims[1:] for eid in claim["evidence_ids"]]
                    return {"block": dict(kind="paragraph", claims=claims[:1]), "abstract": draft["abstract"],
                            "omissions": {eid: "研究者要求本段只保留首项" for eid in dropped}}
                if "previous_candidate" in payload:
                    raise app.host.OutputTruncated("fixture output limit")
                candidate, markdown = synthesis_fixture.candidate(payload["evidence"])
                return synthesis_fixture.model_draft(candidate, markdown)

            app.synthesis_job(folder, state, model)
            old = app.read(folder / "output/.synthesize-s/candidate.json")
            target = old["paragraphs"][1]
            self.assertGreater(len(target["unit_ids"]), 1)
            state.update(synth_run="rev", feedback=[dict(paragraph=target["id"], note="只留首项", source_run="s")])
            app.synthesis_job(folder, state, model)
            revised = app.read(folder / "output/.synthesize-rev/candidate.json")
            notices = [t for t in revised["limitations"] if t.startswith(app.synthesize.OMISSION_PREFIX[True])]
            self.assertTrue(dropped)
            self.assertEqual(notices, [app.synthesize.omission_notice(evidence[eid], "研究者要求本段只保留首项", True)
                                       for eid in dropped])
            app.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")

    def test_global_audit_is_one_disclosure_not_a_rebuild(self):
        with TemporaryDirectory() as temp, patch.object(app, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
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
                    return {"assignments": {str(row["index"]): f'T{row["index"] // 2 + 1}' for row in payload["atoms"]}}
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

            app.synthesis_job(folder, state, model)
            first = app.read(folder / "output/.synthesize-s/candidate.json")
            self.assertEqual(calls, {"outline": 1, "第一组判断": 1, "第二组判断": 1, "global": 1, "abstract": 1})
            self.assertTrue(any(text.endswith("修正第一组跨节逻辑") for text in first["limitations"]))
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, {"outline": 1, "第一组判断": 1, "第二组判断": 1, "global": 1, "abstract": 1})
            state.update(synth_run="rev", feedback=[dict(paragraph=first["paragraphs"][0]["id"],
                         note="再次修订第一组", source_run="s")])
            app.synthesis_job(folder, state, model)
            self.assertEqual(calls, {"outline": 1, "第一组判断": 2, "第二组判断": 1, "global": 2, "abstract": 2})
            app.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")

    def large_synthesis_model(self, calls, *, write):
        """Two-topic large synthesis; write(section, payload) returns the evidence a draft cites."""
        def model(prompt, payload):
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": []}
            if prompt.startswith("Plan one coherent"):
                return {"title": "研究材料", "topics": ["第一组", "第二组"]}
            if prompt.startswith("Assign each supplied atom"):
                return {"assignments": {str(row["index"]): f'T{row["index"] // 2 + 1}' for row in payload["atoms"]}}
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
        _, evidence = app.synthesize.upstream(folder, "r")
        books = {row["source"]: {"fields": {}} for row in evidence.values()}
        return folder, evidence, dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                                      feedback=[], frozen_books=books, history=[])

    def test_review_revision_that_drops_important_evidence_is_rejected(self):
        with TemporaryDirectory() as temp, patch.object(app, "SYNTHESIS_OUTPUT_TOKENS", 300):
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
                    return {"assignments": {str(row["index"]): f'T{row["index"] // 2 + 1}' for row in payload["atoms"]}}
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

            app.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review")
            candidate = app.read(folder / "output/.synthesize-s/candidate.json")
            self.assertEqual({d["status"] for d in candidate["dispositions"].values()}, {"included"})
            self.assertTrue(any(text.startswith(app.collaboration.OPEN_PREFIX + "「第一组」复核修订未通过程序校验")
                                for text in candidate["limitations"]))

    def test_revision_migrates_unaffected_sections_from_an_older_format(self):
        # A draft accepted before an upgrade cites references in its old format; returning one paragraph
        # must recompile its verified unaffected sections in the current format instead of aborting.
        with TemporaryDirectory() as temp, patch.object(app, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder, evidence, state = self.large_synthesis_state(temp)
            calls = Counter()
            model = self.large_synthesis_model(calls, write=lambda section, payload: payload["evidence"])
            current = app.reference_rows
            legacy = lambda *args: [dict(row, provenance="旧版来源路径/" + row["provenance"]) for row in current(*args)]
            with patch.object(app, "reference_rows", legacy):
                app.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review")
            first = app.read(folder / "output/.synthesize-s/candidate.json")
            state.update(synth_run="rev", feedback=[dict(paragraph=first["paragraphs"][0]["id"],
                         note="修订第一组", source_run="s")])
            app.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review", state.get("error"))
            revised = app.read(folder / "output/.synthesize-rev/candidate.json")
            self.assertTrue(revised["references"])
            self.assertFalse(any(row["provenance"].startswith("旧版来源路径/") for row in revised["references"]))
            self.assertEqual(calls["第二组"], 1)

    def test_required_but_unwritten_evidence_is_an_unresolved_omission(self):
        with TemporaryDirectory() as temp, patch.object(app, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder, evidence, state = self.large_synthesis_state(temp)
            skipped = sorted(evidence)[0]
            write = lambda section, payload: {eid: row for eid, row in payload["evidence"].items() if eid != skipped}
            model = self.large_synthesis_model(Counter(), write=write)
            def without_repair(prompt, payload):
                if prompt.startswith("Repair only the supplied failing blocks"):
                    return {"additions": []}
                return model(prompt, payload)
            app.synthesis_job(folder, state, without_repair)
            self.assertEqual(state["phase"], "draft_review")
            decision = app.read(folder / "output/.synthesize-s/candidate.json")["dispositions"][skipped]
            self.assertEqual(decision["status"], "omitted")
            self.assertTrue(decision["important"])
            self.assertEqual(decision["reason"],
                             app.UNRESOLVED_OMISSION[True] + app.OMISSION_UNWRITTEN[True])

    def test_selection_batch_size_budget(self):
        rows = [{"id": str(i), "quote": "中" * 3000} for i in range(6)]
        self.assertEqual(list(app.selection_batches(rows, max_bytes=10000)),
                         [(i, i + 1) for i in range(6)])
        self.assertEqual(list(app.selection_batches([{}] * 136)), [(0, 136)])

    def test_persistent_global_audit_finding_is_disclosed_without_blocking(self):
        with TemporaryDirectory() as temp, patch.object(app, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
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
                    return {"assignments": {str(row["index"]): f'T{row["index"] // 2 + 1}' for row in payload["atoms"]}}
                if prompt.startswith("Audit reviewed sections"):
                    calls["global"] += 1
                    self.assertTrue(all(set(row) == {"title", "blocks", "section_index"} for row in payload["sections"]))
                    return {"issues": [{"sections": [0], "problem": "修正第一组"}] if calls["global"] <= 3 else []}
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
            app.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review")
            self.assertEqual(calls, {"outline": 1, "第一组": 1, "第二组": 1, "global": 1, "abstract": 1})
            app.publish(folder, state, None)
            self.assertEqual(state["phase"], "published")
            report = app.common.unseal(app.read(folder / "output/s/synthesis.json"))
            self.assertTrue(any(text.endswith("修正第一组") for text in report["limitations"]))
            self.assertFalse(any("修正第一组" in text for text in checked))

    def test_open_abstract_finding_is_disclosed(self):
        with TemporaryDirectory() as temp, patch.object(app, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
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
                    return {"assignments": {str(row["index"]): f'T{row["index"] // 2 + 1}' for row in payload["atoms"]}}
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
            app.synthesis_job(folder, state, model)
            note = "abstract：摘要数值无正文支持"
            self.assertFalse(any(note in text for text in checked))
            self.assertTrue(any(text.endswith(note) for text in
                                app.read(folder / "output/.synthesize-s/candidate.json")["limitations"]))

    def test_selection_truncation_splits_only_failed_batch_and_keeps_first_decisions(self):
        atoms = {f"E{i:024x}": {"id": f"E{i:024x}", "summary": str(i)} for i in range(4)}
        calls = []
        def model(prompt, payload):
            ids = [row["id"] for row in payload["atoms"]]
            self.assertTrue(all(i.isdecimal() for i in ids))
            reviewing = "first" in payload
            calls.append((reviewing, len(ids)))
            if reviewing and len(ids) > 2:
                raise app.host.OutputTruncated("fixture limit")
            if reviewing:
                return {"decisions": dict.fromkeys(ids)}
            return {"decisions": {i: {"role": "direct", "reason": "Relevant"} for i in ids}}
        with TemporaryDirectory() as temp:
            request = dict(run="sel",objective="Research")
            decisions, receipts = app.review_selection(Path(temp),request,model,atoms,{},app.selection_policy(None))
            self.assertEqual(calls, [(False, 4), (True, 4), (True, 2), (True, 2)])
            self.assertEqual(set(decisions), set(atoms))
            app.selection.validate_receipts(receipts,decisions)

    def test_selection_invalid_json_and_partial_coverage_retry_only_pending_ids(self):
        atoms = {f"E{i:024x}": {"id": f"E{i:024x}", "summary": str(i)} for i in range(4)}
        calls = []
        def model(prompt, payload):
            ids = [row["id"] for row in payload["atoms"]]
            reviewing = "first" in payload
            calls.append((reviewing, ids))
            self.assertIn(app.json.dumps(ids), prompt)
            if len(calls) == 1:
                raise app.host.InvalidModelOutput("malformed JSON")
            if len(calls) == 2:
                self.assertIn("malformed JSON", prompt)
                ids = ids[:2]
            if reviewing:
                self.assertEqual(set(payload["first"]), set(ids))
                return {"decisions": dict.fromkeys(ids[:2])}
            return {"decisions": {i: {"role": "direct", "reason": "Relevant"} for i in ids}}
        with TemporaryDirectory() as temp:
            request = dict(run="sel",objective="Research")
            decisions, receipts = app.review_selection(Path(temp),request,model,atoms,{},app.selection_policy(None))
            self.assertEqual(calls, [(False, ["0", "1", "2", "3"]), (False, ["0", "1", "2", "3"]),
                                     (False, ["2", "3"]), (True, ["0", "1", "2", "3"]), (True, ["2", "3"])])
            self.assertEqual(set(decisions), set(atoms))
            app.selection.validate_receipts(receipts,decisions)

    def test_selection_retries_invalid_rows_without_repeating_valid_ones(self):
        atoms = {f"E{i:024x}": {"id": f"E{i:024x}", "summary": str(i)} for i in range(3)}
        calls = []
        valid = {"role": "direct", "reason": "Relevant"}
        def model(prompt, payload):
            ids = [row["id"] for row in payload["atoms"]]
            reviewing = "first" in payload
            calls.append((reviewing, ids))
            self.assertIn(app.json.dumps(ids), prompt)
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
            decisions, receipts = app.review_selection(Path(temp),request,model,atoms,{},app.selection_policy(None))
            self.assertEqual(calls, [(False, ["0", "1", "2"]), (False, ["1", "2"]),
                                     (False, ["1", "2"]), (True, ["0", "1", "2"]), (True, ["1"])])
            app.selection.validate_receipts(receipts,decisions)
            self.assertEqual(set(decisions), set(atoms))
            self.assertEqual(decisions[f"E{1:024x}"]["role"], "exclude")

    def test_selection_transport_error_is_not_retried(self):
        atoms = {"E" + "0" * 24: {"id": "E" + "0" * 24, "summary": "Claim"}}
        calls = []
        def model(prompt, payload):
            calls.append(prompt)
            raise app.host.ModelTransportError("offline")
        with TemporaryDirectory() as temp:
            request = dict(run="sel",objective="Research")
            with self.assertRaisesRegex(app.host.ModelTransportError, "offline"):
                app.review_selection(Path(temp),request,model,atoms,{},app.selection_policy(None))
            self.assertEqual(len(calls), 1)
            self.assertFalse(list(Path(temp).rglob("*.json")))

    def test_identical_selection_and_synthesis_reuse(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, _, evidence, _ = app.retrieve.read_publication(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": []}
                return synthesis_fixture.model_draft(candidate, markdown)
            app.synthesis_job(folder, state, model)
            app.publish(folder, state, None)
            state.update(synth_run="new")
            def forbidden(*args):
                self.fail("identical task must not call AI")
            with patch.object(app.synthesize, "upstream", wraps=app.synthesize.upstream) as upstream:
                app.synthesis_job(folder, state, forbidden)
                upstream.assert_called_once()
            self.assertEqual((state["phase"], state["synth_run"]), ("published", "s"))

    def test_revision_receives_frozen_previous_candidate(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books)
            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": []}
                if state["feedback"]:
                    self.assertEqual(payload["previous_candidate"]["markdown"], markdown)
                return synthesis_fixture.model_draft(candidate, markdown)
            app.synthesis_job(folder, state, model)
            state.update(synth_run="revision", feedback=[dict(paragraph="P001", note="修订", source_run="s")])
            app.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review")

    def test_document_first_capacity_and_heading(self):
        rows = [dict(chunk_id=str(i), kind="paragraph", text="Publication credits", location=str(i))
                for i in range(65)]
        groups = list(app.batch_context(rows))
        self.assertEqual([(start, end) for start, end, _, _ in groups], [(0, 65)])
        with patch.object(app, "ATOM_OUTPUT_TOKENS", 20 * app.atom_output_estimate({"text": "Publication credits"}, 0)):
            rows[15]["kind"] = "heading"
            groups = list(app.batch_context(rows))
        self.assertEqual(groups[0][1], 15)
        self.assertEqual([r["chunk_id"] for _, _, group, _ in groups for r in group],
                         [r["chunk_id"] for r in rows])

    def test_parallel_transport_failure_stops_new_requests(self):
        calls = []
        def model(prompt, payload):
            calls.append(payload)
            raise app.host.ModelTransportError("offline")
        def worker(item, generate):
            return generate("test", item)
        with patch.object(app, "retrieval_worker_count", return_value=1):
            with self.assertRaisesRegex(app.host.ModelTransportError, "offline"):
                app.ordered_model_tasks(range(12), worker, model)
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
                state = app.read_project(folder)
                state.update(retrieve_run="catalog", feedback=[], correct=[])
                start = time.perf_counter()
                app.retrieve_job(folder, state, app.collaboration.bounded(model))
                elapsed = time.perf_counter() - start
                self.assertEqual(state["phase"], "evidence_review")
                return peak, calls, round(elapsed, 3)
        short = measure([(f"{i}.txt", f"Oil output increased in region {letter}.".encode())
                         for i, letter in enumerate("ABCD")])
        with patch.object(app, "ATOM_OUTPUT_TOKENS", 20 * app.atom_output_estimate({"text": "Oil output increased in region A."}, 0)):
            long = measure([("long.txt", "\n".join(
                f"Oil output increased in region {chr(65 + i % 26)}." for i in range(80)).encode())])
        print("CONCURRENCY_PROFILE short_files=%s multi_batch=%s" % (short, long), flush=True)
        self.assertEqual(short[:2], (4, 8))
        self.assertEqual(long[:2], (4, 8))
