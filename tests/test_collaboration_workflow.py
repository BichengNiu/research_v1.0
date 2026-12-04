"""Real orchestration and existing stage validators with scripted model responses."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from collections import Counter

from research_app import workflow as app
import test_atom_workflow as atoms_fixture
import test_synthesize as synthesis_fixture
import test_analyze as analysis_fixture


class CollaborationWorkflow(unittest.TestCase):
    def test_metadata_catalog_selection_and_cache_reuse(self):
        seen = []
        fixture = atoms_fixture.AtomWorkflow()
        def model(prompt, data):
            if prompt.startswith("COLLABORATION independent"):
                seen.append(data["stage"])
                if data["stage"] == "selection" and "source fidelity" in prompt:
                    target = data["input"]["atoms"][0]["id"]
                    return {"issues": [{"severity": "major", "target": target,
                                       "problem": "Relevant atom excluded", "evidence": "Original atom",
                                       "suggestion": "Include the relevant atom"}]}
                return {"issues": []}
            if prompt.startswith("COLLABORATION cross"):
                return {"opinions": {key: {"status": "support", "reason": "Source supports inclusion"}
                                     for key in data["issues"]}}
            if prompt.startswith("COLLABORATION main"):
                revised = data["draft"]["decisions"].copy()
                for issue in data["issues"].values():
                    revised[issue["target"]] = {"role": "direct", "reason": "Relevant to the question"}
                return {"result": {"decisions": revised},
                        "decisions": {key: {"status": "accept", "reason": "Source supports inclusion"}
                                      for key in data["issues"]}}
            if prompt.startswith("COLLABORATION targeted"):
                return {"checks": {key: {"status": "resolved", "reason": "Corrected selection"}
                                   for key in data["issues"]}, "regressions": []}
            if "bibliographic" in prompt:
                return {"fields": {}}
            if "Select evidence" in prompt:
                return {"decisions": {row["id"]: {"role": "exclude", "reason": "Initial draft"}
                                      for row in data["atoms"]}}
            self.assertTrue("extraction pass" in prompt or "Review each source chunk" in prompt)
            return fixture.extraction(prompt, data)

        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = app.read_project(folder)
            app.bibliography(folder, state, model)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            self.assertEqual(state["phase"], "evidence_review")
            _, catalog_audit, atoms, _ = app.retrieve.read_publication(folder, "catalog")
            self.assertEqual(len(atoms), 4)
            atom_receipts = catalog_audit["profiles"][0]["coverage"]["review_receipts"]
            self.assertTrue(atom_receipts)
            self.assertTrue(all(len(receipt) == 64 for receipt in atom_receipts.values()))
            for path in (folder / "checkpoints" / "catalog").rglob("*.json"):
                for block in app.common.load_record(path)["accepted"].values():
                    row = block["reviews"][0]
                    self.assertEqual(row["review_receipt"], app.validate.review_record_hash(row, block["evidence"]))
                    self.assertEqual(atom_receipts[row["chunk_id"]], row["review_receipt"])
            request = app.new_selection(folder, "catalog", "Compare oil growth")
            app.prepare_selection(folder, request, model)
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
            self.assertTrue(list((folder / "checkpoints" / request["run"]).rglob("verdict.json")))
            app.prepare_selection(folder, request, lambda *_: self.fail("Selection should be reused"))
            state.update(retrieve_run="catalog-next")
            app.retrieve_job(folder, state, lambda *_: self.fail("Accepted atoms should be reused"))

    def test_synthesis_dialogue_and_analysis_reviewed_before_publication(self):
        stages = []
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books)
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    stages.append(data["stage"])
                    return {"issues": []}
                if "Synthesize all evidence" in prompt:
                    candidate, markdown = synthesis_fixture.candidate(evidence)
                    return {"candidate": candidate, "markdown": markdown}
                if "Only return an object with directions" in prompt:
                    direction = dict(question="为何增长？", value="解释", hypothesis="候选机制", method="ACH",
                                     gap="缺实际数据", limitation="合成资料", evidence_ids=[next(iter(evidence))])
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
            self.assertEqual(Counter(stages), {"synthesis": 2, "analysis-dialogue": 2, "analysis": 2})

    def test_invalid_metadata_prevents_initialization(self):
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.txt", b"Report")], False)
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
            folder = app.create("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = app.read_project(folder)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            _, audit, evidence, _ = app.retrieve.read_publication(folder, "catalog")
            self.assertEqual(len(evidence), 4)
            self.assertIn(omitted, {row["quote"] for row in evidence.values()})
            self.assertEqual(calls, ["extract"])
            self.assertEqual(audit["status"], "provisional")

    def test_failed_review_retries_only_unaccepted_blocks(self):
        fixture = atoms_fixture.AtomWorkflow()
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = app.read_project(folder)
            state.update(retrieve_run="retry", feedback=[], correct=[])
            failed = []
            def bad(prompt, payload):
                result = fixture.extraction(prompt, payload)
                if "extraction pass" not in prompt:
                    cid = payload["chunks"][0]["chunk_id"]
                    failed.append(cid)
                    result["reviews"][cid]["unresolved"] = ["Simulated persistent failure"]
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

    def test_atom_review_retries_with_structured_feedback(self):
        fixture = atoms_fixture.AtomWorkflow()
        observed = []
        def model(prompt, data):
            result = fixture.extraction(prompt, data)
            if "extraction pass" not in prompt:
                if not data["validation_feedback"]:
                    cid = data["chunks"][0]["chunk_id"]
                    result["reviews"][cid]["unresolved"] = ["Check attribution"]
                else:
                    observed.extend(data["validation_feedback"].values())
                    self.assertEqual(len(data["chunks"]), 1)
            return result
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = app.read_project(folder)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            self.assertEqual(len(app.retrieve.read_publication(folder, "catalog")[2]), 4)
            self.assertEqual(len(observed), 1)
            self.assertIn("Check attribution", observed[0])

    def test_writer_correction_and_unresolved_issue_blocks_publication(self):
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r")
            _, evidence = app.synthesize.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            candidate, markdown = synthesis_fixture.candidate(evidence)
            correct = {"candidate": candidate, "markdown": markdown}
            issue = dict(severity="critical", target="draft", problem="Unsupported 2027",
                         evidence="Source says 2026", suggestion="Restore the source year")
            def model(prompt, data, *, unresolved=False):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": [issue] if "source fidelity" in prompt else []}
                if prompt.startswith("COLLABORATION cross"):
                    return {"opinions": {key: dict(status="support", reason="Source confirms")
                                         for key in data["issues"]}}
                if prompt.startswith("COLLABORATION main"):
                    return {"result": correct, "decisions": {
                        key: dict(status="accept", reason="Restored source year") for key in data["issues"]}}
                if prompt.startswith("COLLABORATION targeted"):
                    return {"checks": {key: dict(status="unresolved" if unresolved else "resolved",
                                                reason="Source comparison") for key in data["issues"]}, "regressions": []}
                return {"candidate": candidate, "markdown": markdown.replace("2026", "2027")}
            state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                         feedback=[], frozen_books=books, history=[])
            app.synthesis_job(folder, state, model)
            self.assertEqual(state["phase"], "draft_review")
            app.publish(folder, state, None)
            self.assertIn("2026", (folder / "output/s/synthesis.md").read_text(encoding="utf-8"))
            self.assertNotIn("2027", (folder / "output/s/synthesis.md").read_text(encoding="utf-8"))
            blocked = dict(state, synth_run="blocked", phase="synthesis_queued")
            with self.assertRaisesRegex(ValueError, "重大问题尚未解决"):
                app.synthesis_job(folder, blocked, lambda p, d: model(p, d, unresolved=True))
            self.assertFalse((folder / "output/blocked").exists())
            self.assertFalse((folder / "output/.synthesize-blocked/candidate.md").exists())

    def test_initialization_defers_parse_until_retrieve(self):
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.txt", b"Report")], False)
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
            folder = app.create("alice", "Research", [("report.txt", b"Oil output increased.")], False)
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
            folder = app.create("alice", "Research", [("report.txt", b"Oil output increased 4%.")], False)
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
                folder = app.create("alice", "Concurrency", uploads, False)
                state = app.read_project(folder)
                state.update(retrieve_run="catalog", feedback=[], correct=[])
                start = time.perf_counter()
                app.retrieve_job(folder, state, app.collaboration.bounded(model))
                elapsed = time.perf_counter() - start
                self.assertEqual(state["phase"], "evidence_review")
                return peak, calls, round(elapsed, 3)
        short = measure([(f"{i}.txt", f"Oil output increased in region {letter}.".encode())
                         for i, letter in enumerate("ABCD")])
        long = measure([("long.txt", "\n".join(
            f"Oil output increased in region {chr(65 + i % 26)}." for i in range(80)).encode())])
        print("CONCURRENCY_PROFILE short_files=%s multi_batch=%s" % (short, long), flush=True)
        self.assertEqual(short[:2], (4, 8))
        self.assertEqual(long[:2], (4, 8))
