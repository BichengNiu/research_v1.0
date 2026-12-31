"""Scheduling of the synthesis calls: parallel review units, repairs and limitation check; per-category timeouts."""
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Lock, Thread
import time
import unittest
from unittest.mock import patch

from research_app import jobs as jobs_mod
from research_app import host
from research_app.stages.synthesis import context as context_mod, contracts as synthesis_contracts_mod
from research_app.stages.synthesis import draft as draft_mod
from research_app.stages.synthesis import pipeline as pipeline_mod
from research_app.stages.synthesis import repair as repair_mod
from research_app.stages.synthesis import review as review_mod
from research_app import calls as calls_mod, projects as projects_mod
from research_app.stages.synthesis import collaboration
import test_collaboration_workflow as workflow_tests

OPEN = collaboration.OPEN_PREFIX


def fake_sections(count):
    return [{"candidate": {"dispositions": {}}, "draft": {"title": f"S{i}", "blocks": []}} for i in range(count)]


class ReviewUnits(unittest.TestCase):
    def review(self, run, count=3):
        sections = fake_sections(count)
        with patch.object(review_mod, "review_unit_groups", lambda rows: [[i] for i in range(len(rows))]), \
                patch.object(collaboration, "run", run), \
                patch.object(draft_mod, "validate_draft", side_effect=draft_mod.SynthesisDefect("bad")):
            return review_mod.review_sections(context_mod.SynthesisContext(
                task={"language": "zh"}, evidence={}, books={}, instructions="", payload={"scope": {}},
                generate=lambda prompt, data: {}, root=Path("review")), sections)

    def test_a_rejected_section_revision_keeps_the_other_sections_of_its_unit(self):
        sections = fake_sections(2)
        findings = {"A1": dict(problem="first section finding", section=0),
                    "A2": dict(problem="second section finding", section=1)}

        def run(generate, *args, audit, **kwargs):
            audit.update(open_issues={}, material_issues=findings)
            return {"sections": [dict(index=i, title=f"S{i}", blocks=[{"kind": f"revised {i}"}]) for i in range(2)]}

        def validate(candidate, *args, **kwargs):
            if candidate["title"] == "S0":
                raise draft_mod.SynthesisDefect("bad")
            return {"dispositions": {}}, "", candidate, None, None

        with patch.object(review_mod, "review_unit_groups", return_value=[[0, 1]]), \
                patch.object(collaboration, "run", run), patch.object(draft_mod, "validate_draft", validate):
            result, notes, opinions, _, _ = review_mod.review_sections(context_mod.SynthesisContext(
                task={"language": "zh"}, evidence={}, books={}, instructions="", payload={"scope": {}},
                generate=lambda prompt, data: {}, root=Path("review")), sections)
        self.assertEqual([row["draft"]["blocks"] for row in result], [[], [{"kind": "revised 1"}]])
        self.assertEqual(opinions, [OPEN + "first section finding"])
        self.assertEqual(len(notes), 1)
        self.assertIn("「S0」复核修订未通过程序校验", notes[0])

    def test_a_finding_with_a_malformed_section_survives_a_rejected_revision(self):
        finding = dict(problem="malformed location", section=[0, 1])

        def run(generate, *args, audit, **kwargs):
            audit.update(open_issues={"A1": finding}, material_issues={"A1": finding})
            return {"sections": [dict(index=0, title="S0", blocks=[])]}

        _, notes, opinions, _, _ = self.review(run, count=1)
        self.assertEqual(opinions, [OPEN + "malformed location"])
        self.assertEqual(len(notes), 1)

    def test_review_group_splits_serialize_each_section_once(self):
        sections = fake_sections(16)
        for index, section in enumerate(sections):
            section["draft"]["blocks"] = [{"text": str(index) * 100}]
        with patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", 1), \
                patch.object(review_mod.common, "canonical", wraps=review_mod.common.canonical) as encode:
            self.assertEqual(review_mod.review_unit_groups(sections), [[i] for i in range(16)])
        self.assertEqual(encode.call_count, 16)
        with patch.object(review_mod.common, "canonical", side_effect=AssertionError("no split needed")):
            self.assertEqual(review_mod.review_unit_groups(sections[:1]), [[0]])
            self.assertEqual(review_mod.review_unit_groups([]), [])

    def test_units_run_concurrently_and_merge_in_unit_order(self):
        barrier = Barrier(3, timeout=5)  # all three units must be inside run at once

        def run(generate, *args, checkpoint, audit, **kwargs):
            barrier.wait()
            unit = int(checkpoint.name[-1])
            if unit == 0:
                time.sleep(.3)  # the first unit finishes last, yet is reported first
            if unit == 1:
                raise collaboration.ReviewBlocked("unit one blocked")
            finding = {"problem": f"opinion {unit}"}
            audit.update(open_issues={"x": finding}, material_issues={"x": finding})
            return {"sections": [{"index": unit, "title": f"S{unit}", "blocks": []}]}

        _, notes, opinions, material, _ = self.review(run)
        self.assertEqual(opinions, material)
        self.assertEqual([text.rsplit("：", 1)[-1] for text in opinions], ["opinion 0", "opinion 2"])
        self.assertEqual([text.split("「")[1].split("」")[0] if "「" in text else "blocked" for text in notes],
                         ["S0", "blocked", "S2"])

    def test_failing_unit_stops_the_batch_with_its_error(self):
        def run(generate, *args, checkpoint, **kwargs):
            if checkpoint.name.endswith("1"):
                raise host.ModelTransportError("network down")
            time.sleep(.1)
            return {"sections": []}

        with self.assertRaises(host.ModelTransportError):
            self.review(run)

    def test_review_roles_do_not_share_a_pool_with_the_units(self):
        self.assertFalse(hasattr(collaboration, "_REVIEW_POOL"))
        calls, lock = Counter(), Lock()
        barrier = Barrier(2, timeout=5)

        def generate(prompt, payload):
            if prompt.startswith("COLLABORATION independent"):
                barrier.wait()  # roles A and B overlap inside one run
            with lock:
                calls[prompt[:20]] += 1
            return {"issues": []}

        generate = calls_mod.bounded(generate, identity="test")

        def one(index):
            return collaboration.run(generate, "task", {"n": index}, stage="other", initial={"blocks": []},
                                     checkpoint=None)

        # A single-thread outer pool running nested two-role reviews finishes: no pool is shared.
        outcome = []
        thread = Thread(target=lambda: outcome.append(ThreadPoolExecutor(max_workers=1).submit(one, 0).result()),
                        daemon=True)
        thread.start()
        thread.join(15)
        self.assertFalse(thread.is_alive(), "nested review deadlocked")
        self.assertEqual(outcome, [{"blocks": []}])

    def test_units_with_nested_role_reviews_finish_under_a_busy_outer_pool(self):
        generate = calls_mod.bounded(lambda prompt, payload: {"issues": []}, identity="test")

        def unit(item, model):
            return collaboration.run(generate, "task", {"n": item}, stage="other", initial={"blocks": []},
                                     checkpoint=None)

        done = []
        with patch.dict(os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "4"}):
            thread = Thread(target=lambda: done.append(calls_mod.fan_out(range(12), unit, generate)),
                            daemon=True)
            thread.start()
            thread.join(30)
        self.assertFalse(thread.is_alive(), "nested review deadlocked")
        self.assertEqual(len(done[0]), 12)


class LargeSynthesisSchedule(unittest.TestCase):
    """Real pipeline.run with scripted model responses; two sections, as in the existing orchestration tests."""

    def setUp(self):
        self.model_maker = lambda calls, write: workflow_tests.CollaborationWorkflow.large_synthesis_model(
            self, calls, write=write)
        self.state_maker = lambda temp: workflow_tests.CollaborationWorkflow.large_synthesis_state(self, temp)

    def synthesize(self, wrap, *, patches=()):
        with TemporaryDirectory() as temp, patch.object(synthesis_contracts_mod, "SYNTHESIS_OUTPUT_TOKENS", 300):
            folder, evidence, state = self.state_maker(temp)
            model = self.model_maker(Counter(), lambda section, payload: payload["evidence"])
            with patch.dict(os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "4"}):
                for item in patches:
                    item.start()
                try:
                    pipeline_mod.synthesis_job(folder, state, wrap(model))
                finally:
                    patch.stopall()
            self.assertEqual(state["phase"], "draft_review", state.get("error"))
            return projects_mod.read(folder / "output/.synthesize-s/candidate.json")

    def test_semantic_repairs_generate_in_parallel_and_apply_in_section_order(self):
        barrier = Barrier(2, timeout=5)  # both repairs must be in flight together
        started = []

        def audit(model):
            def wrapped(prompt, payload):
                if prompt.startswith("Audit reviewed sections"):
                    return {"issues": [{"sections": [0], "block": 0, "claim": 0, "type": "other", "problem": "first problem"},
                                       {"sections": [1], "block": 0, "claim": 0, "type": "other", "problem": "second problem"}]}
                return model(prompt, payload)
            return wrapped

        def repair(generate, checkpoint, draft, *args, **kwargs):
            started.append(checkpoint.name)
            barrier.wait()
            if checkpoint.name.endswith("0"):
                time.sleep(.3)  # section 0 finishes last, yet is applied first
            return draft  # unchanged: the program rejects it and keeps the original

        candidate = self.synthesize(audit, patches=[patch.object(repair_mod, "targeted_repair", repair)])
        self.assertCountEqual(started, ["semantic-repair-0", "semantic-repair-1"])
        notes = [text for text in candidate["limitations"] if "定向修改未通过程序校验" in text]
        self.assertEqual([text.split("「")[1].split("」")[0] for text in notes], ["第一组", "第二组"])

    def test_semantic_repair_failure_is_noted_and_the_others_still_apply(self):
        def audit(model):
            def wrapped(prompt, payload):
                if prompt.startswith("Audit reviewed sections"):
                    return {"issues": [{"sections": [0], "block": 0, "claim": 0, "type": "other", "problem": "first problem"},
                                       {"sections": [1], "block": 0, "claim": 0, "type": "other", "problem": "second problem"}]}
                return model(prompt, payload)
            return wrapped

        def repair(generate, checkpoint, draft, *args, **kwargs):
            if checkpoint.name.endswith("0"):
                raise host.ModelTimeoutError("slow")
            return draft

        candidate = self.synthesize(audit, patches=[patch.object(repair_mod, "targeted_repair", repair)])
        notes = [text for text in candidate["limitations"] if "定向修改未通过程序校验" in text]
        self.assertEqual(len(notes), 2)
        self.assertIn("slow", notes[0])

    def test_limitation_check_overlaps_the_abstract_chain(self):
        barrier = Barrier(2, timeout=5)
        seen = Counter()

        def wrap(model):
            def wrapped(prompt, payload):
                if prompt.startswith("Check the supplied editable limitations") or prompt.startswith("Synthesize global abstract"):
                    seen[prompt[:12]] += 1
                    barrier.wait()  # the check and the abstract must be in flight together
                return model(prompt, payload)
            return wrapped

        def limited(model):
            def wrapped(prompt, payload):
                if prompt.startswith("COLLABORATION independent") and "abstract" in payload["draft"]:
                    return {"issues": []}
                if prompt.startswith("Audit reviewed sections"):
                    return {"issues": [{"sections": [0], "type": "other", "problem": "未定位的意见"}]}
                return wrap(model)(prompt, payload)
            return wrapped

        candidate = self.synthesize(limited)
        self.assertEqual(seen, Counter({"Check the su": 1, "Synthesize g": 1}))
        self.assertTrue(any(text.startswith(OPEN) for text in candidate["limitations"]))

    def test_global_and_abstract_open_findings_survive_the_draft_limitation_check(self):
        requests = []
        real_run = collaboration.run

        def run_with_open_abstract(generate, *args, checkpoint=None, audit=None, **kwargs):
            result = real_run(generate, *args, checkpoint=checkpoint, audit=audit, **kwargs)
            if checkpoint is not None and checkpoint.name == "abstract-review":
                audit["open_issues"] = {"A1": {"problem": "摘要意见", "target": None}}
            return result

        def wrap(model):
            def wrapped(prompt, payload):
                if prompt.startswith("Audit reviewed sections"):
                    return {"issues": [{"sections": [0], "type": "other", "problem": "未定位的意见"}]}
                if prompt.startswith("Check the supplied editable limitations"):
                    requests.append(dict(payload["limitations"]))
                    return {"stale": {key: {"kind": "absent", "reason": "正文已修复"}
                                      for key in payload["limitations"] if key not in payload["retained_keys"]}}
                return model(prompt, payload)
            return wrapped

        candidate = self.synthesize(wrap, patches=[patch.object(collaboration, "run", run_with_open_abstract)])
        self.assertEqual(len(requests), 1)
        self.assertTrue(any("意见" in text for text in requests[0].values()))
        self.assertTrue(any("摘要意见" in text for text in candidate["limitations"]))
        self.assertTrue(any("未定位的意见" in text for text in candidate["limitations"]))


class RetainedLimitations(unittest.TestCase):
    def test_retained_entries_lead_the_request_and_are_never_removed(self):
        seen = []

        def model(prompt, payload):
            seen.append(payload["limitations"])
            return {"stale": {"2": {"kind": "duplicate", "of": "1", "reason": "同一局限"}}}

        with TemporaryDirectory() as temp:
            kept = review_mod.current_limitations([OPEN + "新意见", "另一条"], ["正文"], model, Path(temp) / "l.json",
                                           retained=["旧局限"])
        self.assertEqual(seen, [{"1": "旧局限", "2": OPEN + "新意见", "3": "另一条"}])
        self.assertEqual(kept, ["另一条"])

    def test_rejects_duplicate_without_a_kept_target(self):
        for target in (None, "2", "3", "99"):
            with self.subTest(target=target), TemporaryDirectory() as temp:
                stale = {"2": {"kind": "duplicate", "reason": "同一局限"},
                         "3": {"kind": "absent", "reason": "正文已修复"}}
                if target is not None:
                    stale["2"]["of"] = target
                requests = []
                def model(prompt, payload):
                    requests.append(payload["validation_feedback"])
                    return {"stale": stale if len(requests) == 1 else {}}
                kept = review_mod.current_limitations(["当前一", "当前二"], ["正文"], model,
                                               Path(temp) / "l.json", retained=["既有"])
                self.assertEqual(kept, ["当前一", "当前二"])
                self.assertIn("stale[2].of", requests[1])

    def test_no_new_entries_makes_no_call(self):
        with TemporaryDirectory() as temp:
            self.assertEqual(review_mod.current_limitations([], ["正文"], None, Path(temp) / "l.json", retained=["旧"]), [])


class CallTimeouts(unittest.TestCase):
    CATEGORY_PROMPTS = {
        "repair": "Repair only the supplied failing blocks of the assigned section.",
        "review": "COLLABORATION independent review. x",
        "verify": "COLLABORATION targeted verification x",
        "global_audit": "Audit reviewed sections x",
        "draft": "Synthesize all evidence under this task.",
    }

    def timeouts(self, phase="synthesis_queued", **kwargs):
        seen = {}

        def transport(instructions, payload, **options):
            seen[instructions] = options.get("timeout")
            return {}

        generate = jobs_mod.JobProgress().counted(transport, phase=phase)
        for prompt in self.CATEGORY_PROMPTS.values():
            generate(prompt, {}, **kwargs)
        return {name: seen[prompt] for name, prompt in self.CATEGORY_PROMPTS.items()}

    def test_each_category_has_its_own_limit_and_draft_keeps_the_transport_default(self):
        limits = self.timeouts()
        self.assertEqual(limits, {"repair": 90, "review": 180, "verify": 60, "global_audit": 180, "draft": None})
        self.assertTrue(all(limit < 300 for limit in jobs_mod.CALL_TIMEOUTS.values()))

    def test_limits_cover_the_baseline_calls_with_margin(self):
        slowest = {"repair": 18.8, "verify": 9.8, "outline": 10.9, "assignment": 20.2, "limitations": 36.5,
                   "abstract": 33.5, "verdict": 35.6, "review": 54.6, "global_audit": 55.1}
        for category, seconds in slowest.items():
            self.assertGreaterEqual(jobs_mod.CALL_TIMEOUTS[category], 2.5 * seconds, category)

    def test_other_phases_are_untouched(self):
        self.assertEqual(set(self.timeouts(phase="selection_queued").values()), {None})

    def test_phase_wide_timeout_stays_authoritative(self):
        self.assertEqual(set(self.timeouts(timeout=777).values()), {777})

    def test_environment_overrides_one_category_and_is_validated(self):
        with patch.dict(os.environ, {"RESEARCH_CALL_TIMEOUT_REPAIR": "45", "RESEARCH_CALL_TIMEOUT_DRAFT": "400"}):
            limits = self.timeouts()
        self.assertEqual((limits["repair"], limits["draft"], limits["review"]), (45, 400, 180))
        for bad in ("0", "1801", "abc", "-5"):
            with patch.dict(os.environ, {"RESEARCH_CALL_TIMEOUT_REPAIR": bad}), self.assertRaises(ValueError):
                jobs_mod.category_timeout("repair")

    def test_cached_response_ignores_the_timeout(self):
        with TemporaryDirectory() as temp:
            progress = jobs_mod.JobProgress()
            progress.response_dir, progress.response_namespace = Path(temp), "ns"
            calls = []
            generate = progress.counted(lambda i, p, **o: calls.append(o) or {"ok": 1}, phase="synthesis_queued")
            generate("Repair only the supplied failing blocks x", {})
            with patch.dict(os.environ, {"RESEARCH_CALL_TIMEOUT_REPAIR": "45"}):
                generate("Repair only the supplied failing blocks x", {})
            self.assertEqual(calls, [{"timeout": 90}])


class ModelCallSlots(unittest.TestCase):
    def test_default_is_four_and_environment_configures_it(self):
        with patch.dict(os.environ):
            os.environ.pop("RESEARCH_MODEL_CALLS", None)
            self.assertEqual(calls_mod.model_call_slots(), 4)
            os.environ["RESEARCH_MODEL_CALLS"] = "8"
            self.assertEqual(calls_mod.model_call_slots(), 8)

    def test_invalid_values_are_rejected(self):
        for bad in ("0", "17", "x", "", "-1", "2.5"):
            with patch.dict(os.environ, {"RESEARCH_MODEL_CALLS": bad}), self.assertRaises(ValueError):
                calls_mod.model_call_slots()


if __name__ == "__main__":
    unittest.main()
