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
                                   for key in data["issues"]}}
            if "bibliographic" in prompt:
                return {"fields": {}}
            if "Select evidence" in prompt:
                return {"decisions": {row["id"]: {"role": "exclude", "reason": "Initial draft"}
                                      for row in data["atoms"]}}
            return fixture.extraction(prompt, data)

        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = app.read_project(folder)
            app.bibliography(folder, state, model)
            state.update(retrieve_run="catalog", extraction_mode="atoms", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            self.assertEqual(state["phase"], "evidence_review")
            self.assertEqual(len(app.retrieve.read_publication(folder, "catalog")[2]), 4)
            request = app.new_selection(folder, "catalog", "Compare oil growth")
            app.prepare_selection(folder, request, model)
            _, evidence = app.synthesize.upstream(folder, request["run"])
            self.assertEqual(len(evidence), 1)
            self.assertEqual(Counter(seen), {"bibliography": 2, "extraction-adjudication": 2, "selection": 2})
            self.assertTrue(list((folder / "checkpoints" / request["run"]).rglob("verdict.json")))
            app.prepare_selection(folder, request, lambda *_: self.fail("Selection should be reused"))
            state.update(retrieve_run="catalog-next")
            app.retrieve_job(folder, state, lambda *_: self.fail("Accepted atoms should be reused"))

    def test_synthesis_dialogue_and_analysis_reviewed_before_publication(self):
        stages = []
        with TemporaryDirectory() as temp:
            folder = synthesis_fixture.project(Path(temp) / "project")
            synthesis_fixture.retrieval(folder, "r", ["oil"])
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

    def test_extraction_retries_with_structured_review_feedback(self):
        fixture = atoms_fixture.AtomWorkflow()
        observed = []
        issue = {"severity": "major", "target": "source block", "problem": "Oil output claim missing",
                 "evidence": "The UAE reported higher oil output.", "suggestion": "Check this original claim"}
        def model(prompt, data):
            if prompt.startswith("COLLABORATION independent"):
                if "source fidelity" in prompt and not data["input"]["validation_feedback"]:
                    return {"issues": [issue]}
                return {"issues": []}
            if prompt.startswith("COLLABORATION cross"):
                return {"opinions": {"A1": {"status": "support", "reason": "Source supports the issue"}}}
            if prompt.startswith("COLLABORATION main"):
                return {"result": data["draft"], "decisions": {
                    "A1": {"status": "accept", "reason": "Needs checking"}}}
            if prompt.startswith("COLLABORATION targeted"):
                return {"checks": {"A1": {"status": "unresolved", "reason": "Re-extract original block"}}}
            if "extraction pass" in prompt and data["validation_feedback"]:
                observed.append(data["validation_feedback"]["review_issues"]["A1"])
            return fixture.extraction(prompt, data)
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"RESEARCH_DATA_DIR": temp}):
            folder = app.create("alice", "Research", [("report.docx", atoms_fixture.word_document())], False)
            state = app.read_project(folder)
            state.update(retrieve_run="catalog", extraction_mode="atoms", feedback=[], correct=[])
            app.retrieve_job(folder, state, model)
            self.assertEqual(len(app.retrieve.read_publication(folder, "catalog")[2]), 4)
            self.assertEqual(len(observed), 2)
            self.assertEqual(observed[0]["problem"], issue["problem"])
            self.assertEqual(observed[0]["evidence"], issue["evidence"])
            self.assertEqual(observed[0]["verification"]["A"]["status"], "unresolved")
