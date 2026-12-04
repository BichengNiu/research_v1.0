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
            self.assertIn("extraction pass", prompt)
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
            receipt_hashes = {app.common.key(app.common.load_record(path)) for path in
                              (folder / "checkpoints" / "catalog").rglob("receipt.json")}
            self.assertTrue(set(atom_receipts.values()) <= receipt_hashes)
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
            self.assertEqual(Counter(seen), {"bibliography": 2, "atom-review": 2, "selection": 2})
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

    def test_failed_review_prevents_initialization(self):
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.txt", b"Report")], False)
            def model(prompt, data, **kwargs):
                if prompt.startswith("COLLABORATION independent"):
                    return {"invalid": []}
                return {"fields": {}}
            with patch.object(app.host, "model", side_effect=model):
                app.work_once(folder, "test-key")
            state = app.read_project(folder)
            self.assertEqual(state["phase"], "blocked")
            self.assertFalse(state["books"])

    def test_atom_review_adds_omitted_claim_without_reextracting(self):
        fixture = atoms_fixture.AtomWorkflow()
        omitted = "The UAE reported higher oil output."
        calls = []
        def model(prompt, data):
            if prompt.startswith("COLLABORATION independent"):
                if data["stage"] == "atom-review" and "source fidelity" in prompt:
                    chunk = next(row for row in data["input"]["chunks"] if row["text"] == omitted)
                    return {"issues": [dict(severity="major", target=chunk["chunk_id"],
                                            problem="Oil claim omitted", evidence=omitted,
                                            suggestion="Add the source claim")]}
                return {"issues": []}
            if prompt.startswith("COLLABORATION cross"):
                return {"opinions": {key: dict(status="support", reason="Source confirms")
                                     for key in data["issues"]}}
            if prompt.startswith("COLLABORATION main"):
                original = data["input"]
                item = next(row for row in fixture.extraction("extraction pass",
                    {"target": original["chunks"], "adjacent": original["adjacent"]})["evidence"]
                            if row["quote"] == omitted)
                cid = item.pop("chunk_id")
                draft = data["draft"]
                draft["reviews"][cid]["add"] = [item]
                return {"result": draft, "decisions": {
                    key: dict(status="accept", reason="Exact source claim added") for key in data["issues"]}}
            if prompt.startswith("COLLABORATION targeted"):
                return {"checks": {key: dict(status="resolved", reason="Source claim added")
                                   for key in data["issues"]}, "regressions": []}
            result = fixture.extraction(prompt, data)
            if "extraction pass" in prompt:
                calls.append("extract")
                result["evidence"] = [row for row in result["evidence"] if row["quote"] != omitted]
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

    def test_atom_review_retries_with_structured_feedback(self):
        fixture = atoms_fixture.AtomWorkflow()
        observed = []
        issue = {"severity": "major", "target": "source block", "problem": "Check attribution",
                 "evidence": "The UAE reported higher oil output.", "suggestion": "Recheck the exact source"}
        def model(prompt, data):
            if prompt.startswith("COLLABORATION independent"):
                if "source fidelity" in prompt and data["input"]["validation_feedback"]:
                    observed.append(data["input"]["validation_feedback"]["collaboration"]["issues"]["A1"])
                if "source fidelity" in prompt and not data["input"]["validation_feedback"]:
                    return {"issues": [issue]}
                return {"issues": []}
            if prompt.startswith("COLLABORATION cross"):
                return {"opinions": {"A1": {"status": "support", "reason": "Source supports the issue"}}}
            if prompt.startswith("COLLABORATION main"):
                return {"result": data["draft"], "decisions": {"A1": {"status": "accept", "reason": "Needs checking"}}}
            if prompt.startswith("COLLABORATION targeted"):
                return {"checks": {"A1": {"status": "unresolved", "reason": "Recheck original block"}}, "regressions": []}
            self.assertIn("extraction pass", prompt)
            return fixture.extraction(prompt, data)
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = app.read_project(folder)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            self.assertEqual(len(app.retrieve.read_publication(folder, "catalog")[2]), 4)
            self.assertEqual(len(observed), 1)
            self.assertEqual(observed[0]["evidence"], issue["evidence"])
            self.assertEqual(observed[0]["verification"]["A"]["status"], "unresolved")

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

    def test_initialization_parse_is_reused_by_retrieve(self):
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.txt", b"Report")], False)
            state = app.read_project(folder)
            app.bibliography(folder, state, lambda prompt, data:
                             {"issues": []} if prompt.startswith("COLLABORATION independent") else {"fields": {}})
            with patch.object(app.ingest, "parse_document", side_effect=AssertionError("Unexpected reparse")):
                source = state["sources"][0]["source"]
                self.assertEqual(app.parsed_upload(folder, source)["parse_status"], "parsed")
                plan = app.retrieve.plan(folder, "cached")
                self.assertEqual(plan["metrics"]["parse_reused"], 1)
                self.assertEqual(plan["metrics"]["parsed"], 0)

    def test_clean_batch_needs_only_extraction_and_two_reviews(self):
        fixture = atoms_fixture.AtomWorkflow()
        calls = []
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.txt", b"Oil output increased.")], False)
            state = app.read_project(folder)
            def model(prompt, data):
                calls.append(prompt)
                if prompt.startswith("COLLABORATION independent"):
                    self.assertIn("first", data["input"])
                    return {"issues": []}
                self.assertIn("extraction pass", prompt)
                return fixture.extraction(prompt, data)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            self.assertEqual(len(calls), 3)
            self.assertEqual(sum("extraction pass" in p for p in calls), 1)
            self.assertFalse(list((folder / "checkpoints" / "catalog").rglob("draft.json")))

    def test_unmapped_numbers_force_adjudication_even_if_reviewers_miss_them(self):
        fixture = atoms_fixture.AtomWorkflow()
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.txt", b"Oil output increased 4%.")], False)
            state = app.read_project(folder)
            def model(prompt, data):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": []}
                if prompt.startswith("COLLABORATION cross"):
                    return {"opinions": {key: dict(status="support", reason="Unmapped number")
                                         for key in data["issues"]}}
                if prompt.startswith("COLLABORATION main"):
                    self.assertTrue(any(key.startswith("P") for key in data["issues"]))
                    # Leave the numeric value unresolved: deterministic validation must block.
                    return {"result": data["draft"], "decisions": {key: dict(status="accept", reason="Checked")
                                                               for key in data["issues"]}}
                if prompt.startswith("COLLABORATION targeted"):
                    return {"checks": {key: dict(status="resolved", reason="Checked")
                                       for key in data["issues"]}, "regressions": []}
                return {"evidence": [], "reasons": {row["chunk_id"]: "No claim extracted" for row in data["target"]}}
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
            f"Oil output increased in region {chr(65 + i % 26)}." for i in range(32)).encode())])
        print("CONCURRENCY_PROFILE short_files=%s multi_batch=%s" % (short, long), flush=True)
        self.assertEqual(short[:2], (4, 12))
        self.assertEqual(long[:2], (4, 12))
