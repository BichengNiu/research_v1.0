"""Batch N: late-stage format failures are recoverable, diagnosable offline and counted."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research_app import workflow as app
import test_semantic_review as base
import test_sentence_patch as patching
import test_synthesize as synthesis_fixture

IDS = base.IDS
EVIDENCE = deepcopy(base.EVIDENCE)
EVIDENCE[IDS[0]].update(quote="机构A预计2027年增长7.7%。", summary="机构A预计2027年增长7.7%。")
SUPPORTED = {"text": "机构A预计2027年增长7.7%", "evidence_ids": [IDS[0]]}
UNSUPPORTED = {"text": "机构A预计2027年增长7.7%", "evidence_ids": [IDS[1]]}


class Scripted(base.Run):
    """base.Run with a scripted abstract, global audit and recorded prompts; keeps its checkpoint directory."""

    def __init__(self, test, *, abstract=None, **kwargs):
        super().__init__(test, **kwargs)
        self.abstract, self.prompts = abstract, []

    def model(self, prompt, data):
        self.prompts.append((prompt, data))
        if prompt.startswith("Synthesize global abstract") and self.abstract:
            self.calls["abstract"] += 1
            return {"abstract": self.abstract(data)}
        if prompt.startswith("Repair only the abstract"):
            self.calls["abstract_repair"] += 1
            return self.abstract_repair(data)
        return super().model(prompt, data)

    def run(self, directory=None):
        with TemporaryDirectory() as temp:
            self.root = Path(directory or temp)
            self.candidate, self.markdown = app.large_synthesis(
                synthesis_fixture.TASK, EVIDENCE, {"sources/a.txt": {"fields": {}}}, "Synthesize all evidence",
                {"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": EVIDENCE, "feedback": []},
                app.collaboration.bounded(self.model), self.root)
        return self

    def attempt(self, directory):
        """Run to the end; keep the checkpoint files and report the blocking error, if any."""
        self.error = None
        try:
            self.run(directory)
        except ValueError as exc:
            self.error = exc
        return self

    def rejected(self):
        return [app.common.load_record(path) for path in sorted((self.root / "rejected-repairs").glob("*.json"))]


class GlobalReviewBlock(unittest.TestCase):
    def issue(self, **fields):
        return {**dict(sections=[0], problem="同一事实在两节重复叙述"), **fields}

    def test_out_of_range_block_is_unlocated_but_the_finding_is_kept_and_disclosed(self):
        for block in (99, -1):
            run = Scripted(self, issues=lambda data: [self.issue(block=block, type="repeated_fact")]).run()
            self.assertEqual(run.calls["repair"], 0)
            self.assertEqual(run.calls["audit"], 1)
            self.assertTrue(any("同一事实在两节重复叙述" in text for text in run.candidate["limitations"]),
                            run.candidate["limitations"])

    def test_valid_block_still_drives_the_located_repair(self):
        def finding(data):
            section, block = base.Run.sentence_location(data, IDS[1])
            return [self.issue(sections=[section], block=block, type="forecast_versions", evidence_ids=[IDS[1]])]
        run = Scripted(self, issues=finding, repair=lambda data: {"patches": [
            base.patch_first_claim(data["failing_blocks"][0], "机构A关于研究事项 1 的来源陈述（已补充版本说明）。")]}).run()
        self.assertEqual(run.calls["repair"], 1)

    def test_a_non_integer_block_or_missing_field_is_still_rejected_and_kept_for_diagnosis(self):
        for bad in (dict(sections=[0], block="3", problem="x"), dict(sections=[0])):
            with TemporaryDirectory() as temp:
                run = Scripted(self, issues=lambda data: [bad]).attempt(temp)
                self.assertIsInstance(run.error, ValueError)
                self.assertEqual(run.calls["audit"], 3)
                records = run.rejected()
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["stage"], "global-audit")
                self.assertEqual(records[0]["response"], {"issues": [bad]})
                self.assertTrue(records[0]["reason"])


class AbstractRepair(unittest.TestCase):
    def test_refused_abstract_patch_is_not_requested_again(self):
        with TemporaryDirectory() as temp:
            args = Path(temp), [UNSUPPORTED], EVIDENCE, set(IDS), True
            calls = []
            self.assertIsNone(app.repair_global_abstract(lambda *args: calls.append(args) or {}, *args))
            self.assertEqual(len(calls), 1)
            self.assertIsNone(app.repair_global_abstract(lambda *args: self.fail("unexpected retry"), *args))

    def test_number_supported_by_body_evidence_is_repaired_by_one_sentence_patch(self):
        run = Scripted(self, abstract=lambda data: [UNSUPPORTED])

        def repair(data):
            (failing,) = data["failing_sentences"]
            self.assertEqual((failing["claim"], failing["text"]), (0, UNSUPPORTED["text"]))
            self.assertEqual(failing["evidence_ids"], [IDS[1]])
            self.assertIn("7.7", failing["error"])
            self.assertEqual(data["supporting_evidence"], [IDS[0]])
            self.assertIn(IDS[0], data["evidence"])
            return {"patches": [dict(claim=0, **SUPPORTED)]}
        run.abstract_repair = repair
        run.run()
        self.assertEqual(run.calls["abstract_repair"], 1)
        self.assertEqual(run.calls["abstract"], 1)
        self.assertIn(IDS[0], run.candidate["abstract"])

    def test_number_without_body_support_still_blocks_after_the_bounded_attempts(self):
        run = Scripted(self, abstract=lambda data: [dict(UNSUPPORTED, text="机构A预计2027年增长88.8%")])
        run.abstract_repair = lambda data: {"patches": [dict(claim=0, text="机构A预计2027年增长88.8%",
                                                             evidence_ids=[IDS[0]])]}
        with TemporaryDirectory() as temp:
            run.attempt(temp)
            self.assertIsInstance(run.error, ValueError)
            self.assertIn("unsupported numbers", str(run.error))
            self.assertLessEqual(run.calls["abstract_repair"], 1)
            self.assertEqual(run.calls["abstract"], 3)
            reasons = [row["reason"] for row in run.rejected() if row["stage"] == "abstract"]
            self.assertTrue(reasons and all("unsupported numbers" in reason for reason in reasons), reasons)
            self.assertTrue(all("response" in row for row in run.rejected()))

    def test_patch_naming_an_unfailing_sentence_is_rejected_and_kept(self):
        good = {"text": "机构A关于研究事项 1 的来源陈述", "evidence_ids": [IDS[1]]}
        run = Scripted(self, abstract=lambda data: [good, UNSUPPORTED])
        changed = dict(good, text="机构A关于研究事项 1 的来源陈述（改写）")
        run.abstract_repair = lambda data: {"patches": [dict(claim=0, **changed), dict(claim=1, **SUPPORTED)]}
        with TemporaryDirectory() as temp:
            run.attempt(temp)
            self.assertIsInstance(run.error, ValueError)
            stages = [row["stage"] for row in run.rejected()]
            self.assertIn("abstract-repair", stages)


class MalformedAbstract(unittest.TestCase):
    def test_non_list_citations_are_retried_not_crashed(self):
        for bad in (None, "E1", 5):
            answers = iter([[dict(UNSUPPORTED, evidence_ids=bad)], [SUPPORTED]])
            run = Scripted(self, abstract=lambda data: next(answers))
            run.abstract_repair = lambda data: self.fail("malformed claim must not be patched")
            run.run()
            self.assertEqual(run.calls["abstract"], 2)
            self.assertEqual(run.calls["abstract_repair"], 0)


class RejectedLimitations(unittest.TestCase):
    def test_rejected_consistency_response_is_kept_with_its_reason(self):
        run = Scripted(self, stale=lambda data: {"99": "不存在的条目"})
        run.issues = lambda data: [dict(sections=[0], problem="正文覆盖不足")]
        with TemporaryDirectory() as temp:
            run.attempt(temp)
            self.assertIsInstance(run.error, ValueError)
            rows = [row for row in run.rejected() if row["stage"] == "limitations"]
            self.assertTrue(rows)
            self.assertEqual(rows[0]["response"], {"stale": {"99": "不存在的条目"}})
            self.assertIn("stale", rows[0]["reason"])


class EmptyRepairFeedback(unittest.TestCase):
    def repair(self, responses, *, replayed=False):
        draft = {"blocks": [patching.paragraph(patching.claim(0), patching.broken(1))]}
        defect = app.SynthesisDefect("block:0: x", blocks={0: ["block:0: x"]})
        seen, queue, empties = [], list(responses), []

        class Progress(app.JobProgress):
            def record_empty_repair(self):
                super().record_empty_repair()
                empties.append(1)

        def generate(prompt, payload):
            seen.append(payload)
            if not replayed:
                progress.record("repair", "repair")  # a replayed cache hit records no model call
            return queue.pop(0)

        progress = Progress()
        generate.run_progress = progress
        with TemporaryDirectory() as temp:
            repaired = app.targeted_repair(generate, Path(temp), draft, defect, patching.EVIDENCE,
                                           synthesis_fixture.TASK, section_title="测试", attempt=0)
            rejected = list((Path(temp) / "rejected-repairs").glob("*.json"))
            records = [app.common.load_record(path) for path in rejected]
        return repaired, seen, progress, records

    def test_empty_response_gets_explicit_feedback_and_is_counted(self):
        for empty in ({}, {"patches": []}, {"patches": [], "replacements": [], "additions": []}):
            repaired, seen, progress, records = self.repair([empty, {"patches": [patching.patch(0, 1, 1)]}])
            feedback = seen[1]["validation_feedback"]
            self.assertIn("at least one patch", feedback)
            self.assertIn("0:1", feedback)  # the failing sentence is named
            self.assertIn(patching.IDS[0], feedback)  # and the evidence it may cite
            self.assertEqual(progress.empty_repairs, 1)
            self.assertEqual(repaired["blocks"][0]["claims"][1], patching.claim(1))
            self.assertEqual([row["stage"] for row in records], ["repair"])
            self.assertEqual(records[0]["response"], empty)

    def test_an_empty_response_replayed_from_the_cache_is_not_counted_again(self):
        _, seen, progress, _ = self.repair([{}, {"patches": [patching.patch(0, 1, 1)]}], replayed=True)
        self.assertIn("at least one patch", seen[1]["validation_feedback"])
        self.assertEqual((progress.calls, progress.empty_repairs), (0, 0))

    def test_non_empty_rejection_is_not_counted_as_empty(self):
        _, seen, progress, _ = self.repair([{"patches": [patching.patch(5, 0, 1)]}, {"patches": [patching.patch(0, 1, 1)]}])
        self.assertNotIn("at least one patch", seen[1]["validation_feedback"])
        self.assertEqual(progress.empty_repairs, 0)

    def test_the_count_is_exposed_next_to_the_call_counts(self):
        progress = app.JobProgress()
        progress.record_empty_repair()
        progress.record_empty_repair()
        self.assertEqual(progress.empty_repairs, 2)


if __name__ == "__main__":
    unittest.main()
