"""Quality metrics read run artifacts only: they count what the pipeline recorded and call no model."""
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import live_synthesis_baseline as baseline
import synthesis_quality_metrics as metrics

common, synthesize = metrics.common, metrics.synthesize
EID, OTHER = "E" + "a" * 24, "E" + "b" * 24


def row(eid, **fields):
    return {**dict(id=eid, quote="机构甲预计2026年增长3.5%。", summary="机构甲预计2026年增长3.5%", value_literal="3.5%",
                   original_institution="机构甲", relevance="direct", information_type="预测/估计数据"), **fields}


def unit(uid, statement, eids):
    return dict(id=uid, statement=statement, evidence_ids=eids)


def data(**overrides):
    base = dict(candidate=dict(units=[], dispositions={}, limitations=[], abstract=""), evidence={},
                task=dict(language="zh-CN"), usage=None, titles=["第一节", "第二节", "第三节"], units=[], abstract=None,
                global_issues=[], stale={}, repaired_sections=set())
    return {**base, **overrides}


def review(material, decisions, open_ids, issues):
    return dict(receipt=dict(issues=len(issues), material=material, decisions=decisions, open=open_ids),
                issues={f"A{n}": issue for n, issue in enumerate(issues, 1)})


class BaselinePaths(unittest.TestCase):
    def run_cli(self, output):
        argv = ["baseline", "source", output, "--seal", "test", "--trials", "1"]
        with patch.object(sys, "argv", argv), patch.object(sys, "path", sys.path.copy()), \
                patch.object(baseline.subprocess, "run"), patch.object(baseline, "trial") as trial:
            trial.return_value = {"phase": "draft_review"}
            with self.assertRaises(SystemExit) as stopped:
                baseline.main()
            return stopped.exception.code, trial

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temp.name)
        Path("source").mkdir()

    def test_relative_output_is_absolute_before_trial(self):
        code, trial = self.run_cli("other/../output")
        self.assertEqual(code, 0)
        self.assertEqual(trial.call_args.args[1].output, Path.cwd() / "output")

    def test_nested_output_is_rejected_before_trial(self):
        for output in ("source", "other/../source/nested"):
            with self.subTest(output=output), patch.object(sys, "stderr", io.StringIO()):
                code, trial = self.run_cli(output)
                self.assertNotEqual(code, 0)
                trial.assert_not_called()
                self.assertFalse(Path("source/nested").exists())


class Metrics(unittest.TestCase):
    def test_auto_discovered_empty_replay_log_keeps_quality_metrics(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "data2/unified/projects/test"
            (root / "summary-2.json").write_text('{"run":"run"}', encoding="utf-8")
            log = root / "calls.json"
            for content in ("[]", '[{"stage":"trial1"}]', ""):
                log.write_text(content, encoding="utf-8")
                with self.subTest(content=content), patch.object(metrics, "load", return_value=data()), \
                        patch.object(sys, "argv", ["metrics", str(project), "run"]), \
                        patch.object(sys, "stdout", io.StringIO()) as output:
                    metrics.main()
                    self.assertEqual(json.loads(output.getvalue()), metrics.metrics(data()))
            log.write_text("[]", encoding="utf-8")
            with patch.object(metrics, "load", return_value=data()), \
                    patch.object(sys, "argv", ["metrics", str(project), "run", "--calls", str(log)]):
                with self.assertRaisesRegex(ValueError, "No calls match"):
                    metrics.main()


    def test_numbers_and_coverage_use_the_pipeline_checks(self):
        evidence = {EID: row(EID), OTHER: row(OTHER, summary="另一事实", quote="机构甲预计2027年增长4.0%。",
                                               value_literal="4.0%")}
        candidate = dict(
            units=[unit("S001", "机构甲预计2026年增长3.5%", [EID]), unit("S002", "机构甲预计2026年增长9.9%", [EID])],
            dispositions={EID: dict(status="included", important=True),
                          OTHER: dict(status="omitted", important=True, reason="范围外")},
            limitations=[], abstract="机构甲预计2026年增长3.5%。[" + EID + "]")
        coverage = metrics.m1_coverage(candidate, evidence, dict(language="zh-CN"))
        self.assertEqual((coverage["important"], coverage["important_covered"], coverage["omitted_important"],
                          coverage["omitted_important_undisclosed"]), (2, 1, 1, 1))
        candidate["limitations"] = [synthesize.omission_notice(evidence[OTHER], "范围外", True)]
        self.assertEqual(metrics.m1_coverage(candidate, evidence, dict(language="zh-CN"))
                         ["omitted_important_undisclosed"], 0)
        numbers = metrics.m2_numbers(candidate, evidence)
        self.assertEqual((numbers["body"]["with_numbers"], numbers["body"]["unsupported_number_sentences"],
                          numbers["body"]["number_support_rate"]), (2, 1, 0.5))
        self.assertEqual(numbers["abstract"]["number_support_rate"], 1.0)

    def test_review_flow_separates_unlocated_from_resolved_and_checks_final_disclosure(self):
        issues = [dict(severity="major", problem="数字缺少支持", target="section 0", block=1),
                  dict(severity="major", problem="位置缺失", target="section 0, block 2"),
                  dict(severity="minor", problem="措辞", target="x")]
        flow = metrics.funnel(review(2, {"A1": "accept"}, ["A2"], issues),
                              [metrics.collaboration.open_note(issues[1])])
        self.assertEqual((flow["material"], flow["structured_location"], flow["adjudicated"], flow["resolved"],
                          flow["open"], flow["open_never_adjudicated"], flow["open_in_final_limitations"]),
                         (2, 1, 1, 1, 1, 1, 1))
        flow = metrics.funnel(review(2, {"A1": "accept"}, ["A2"], issues), [])
        self.assertEqual(flow["open_in_final_limitations"], 0)

    def test_global_findings_are_repaired_disclosed_or_lost(self):
        problems = [dict(sections=[0], block=1, type="repeated_fact", problem="第1节与第2节重复陈述同一预测"),
                    dict(sections=[1], block=2, type="repeated_fact", problem="第2节重复陈述另一预测"),
                    dict(sections=[2], block=None, type="forecast_versions", problem="版本口径未区分"),
                    dict(sections=[2], block=None, type="repeated_fact", problem="没有任何去向的重复")]
        limitations = ["AI 复核未决，待研究者复核：版本口径未区分", "「第二节」AI 语义审查意见的定向修改未通过程序校验，保留原稿：x"]
        state = data(global_issues=problems, repaired_sections={0, 1}, candidate=dict(limitations=limitations))
        self.assertEqual([r["status"] for r in metrics.global_status(state)], ["repaired", "lost", "disclosed", "lost"])
        repeats = metrics.m5_repeats(state)
        self.assertEqual((repeats["repeated_fact"], repeats["repaired"], repeats["unrepaired_undisclosed"]), (3, 1, 2))
        self.assertEqual(metrics.m6_attribution(state)["forecast_versions"]["disclosed"], 1)
        self.assertEqual(metrics.m3_review_flow(state)["global_audit"],
                         dict(issues=4, located=2, repaired=1, disclosed=1, lost=2))

    def test_numbered_section_failure_overrides_cached_repair(self):
        issues = [dict(sections=[0], block=1, type="repeated_fact", problem="重复陈述"),
                  dict(sections=[0], block=2, type="forecast_versions", problem="版本未区分")]
        limitations = ["「第1节 经济增长」AI 语义审查意见的定向修改未通过程序校验，保留原稿：x",
                       metrics.collaboration.open_note(issues[0]), metrics.collaboration.open_note(issues[1])]
        state = data(titles=["第1节 经济增长"], global_issues=issues, repaired_sections={0},
                     candidate=dict(limitations=limitations))
        self.assertEqual(metrics.m3_review_flow(state)["global_audit"],
                         dict(issues=2, located=2, repaired=0, disclosed=2, lost=0))
        self.assertEqual(metrics.m5_repeats(state)["disclosed"], 1)
        self.assertEqual(metrics.m6_attribution(state)["forecast_versions"]["disclosed"], 1)

    def test_disclosure_retention_reads_stale_kinds(self):
        legacy = metrics.m4_disclosure(data(stale={"1": "S1与S2重复", "3": "理由"}, candidate=dict(limitations=["x"])))
        self.assertEqual((legacy["stale"], legacy["highest_key"], legacy["stale_by_kind"],
                          legacy["stale_reason_mentions_duplicate"]), (2, 3, {"unspecified": 2}, 1))
        typed = metrics.m4_disclosure(data(stale={"1": dict(kind="duplicate", of="2", reason="r"),
                                                  "3": dict(kind="duplicate", reason="r")},
                                           candidate=dict(limitations=[])))
        self.assertEqual((typed["stale_by_kind"], typed["duplicates_without_kept_key"]), ({"duplicate": 2}, 1))

    def test_program_repairs_are_appended_after_limitation_filtering(self):
        notes = {"1": "待检查", "2": "其他说明"}
        messages = [dict(content="Each limitation was written"), dict(content=dict(limitations=notes))]
        with TemporaryDirectory() as temp:
            path = Path(temp) / "recording.jsonl"
            path.write_text(json.dumps(dict(request=dict(messages=messages), result={})), encoding="utf-8")
            state = data(candidate=dict(limitations=["终稿跨节重复事实已定向修复：x"]))
            issue = dict(problem="p", severity="major", block=1)
            state["units"] = [review(2, {}, [], [issue, dict(issue, problem="q")])]
            with path.open("a", encoding="utf-8") as stream:
                messages = [dict(content="COLLABORATION main adjudication"),
                            dict(content=dict(focus={}, issues={"A1": issue}))]
                stream.write("\n" + json.dumps(dict(request=dict(messages=messages))))
            metrics.recorded_inputs(path, state)
        self.assertEqual(metrics.funnel(state["units"][0], [])["located"], 1)
        self.assertEqual(metrics.m4_disclosure(state)["entered"], 2)
        self.assertEqual(metrics.m5_repeats(state)["program_dedup_calls"], 1)
        self.assertEqual(metrics.m5_repeats(data())["program_dedup_calls"], 0)

    def test_timing_splits_the_pipeline_into_ordered_phases(self):
        def call(start, head, seconds, **extra):
            return dict(started=start, head=head, seconds=seconds, returncode=0, usage={"output_tokens": 10}, **extra)
        calls = [call(0, "Plan one coherent pyramid", 10), call(10, "Assign each supplied atom to", 10),
                 call(20, "Synthesize all evidence for", 30), call(30, "Repair only the supplied failing blocks", 5),
                 call(50, "COLLABORATION independent review. x", 20), call(70, "Audit reviewed sections", 10),
                 call(80, "Repair only the supplied failing blocks", 5),
                 call(90, "Synthesize global abstract", 10), call(100, "COLLABORATION independent review. y", 10),
                 call(110, "Each limitation was written", 10, error="timeout")]
        timing = metrics.m7_timing(data(), calls)
        self.assertEqual(list(timing["phases"]), ["outline", "assignment", "drafting", "unit_review", "global_audit",
                                                  "semantic_repair", "abstract_chain", "limitations"])
        self.assertEqual((timing["wall_seconds"], timing["timeouts"], timing["calls_logged"]), (120, 1, 10))
        self.assertEqual(timing["phases"]["drafting"]["calls"], 2)
        self.assertEqual(timing["phases"]["abstract_chain"]["calls"], 2)
        self.assertEqual(timing["phases"]["unit_review"]["seconds"], 20)

    def test_loader_reads_checkpoint_receipts_and_ignores_missing_stages(self):
        with TemporaryDirectory() as temp:
            large = Path(temp) / "large"
            unit_folder = large / "review-unit-0" / "abc"
            unit_folder.mkdir(parents=True)
            common.save_record(unit_folder / "receipt.json", dict(issues=1, material=1, decisions={}, open=["A1"]))
            common.save_record(unit_folder / "review-A.json", dict(issues=[dict(severity="major", problem="p")]))
            common.save_record(unit_folder / "verify-A-2.json", dict(regressions=[dict(problem="new")]))
            loaded = metrics.load_review(large / "review-unit-0")
            self.assertEqual(loaded["receipt"]["open"], ["A1"])
            self.assertEqual(loaded["issues"]["A1"]["problem"], "p")
            self.assertEqual(loaded["issues"]["A-new-1-2"]["problem"], "new")
            self.assertIsNone(metrics.load_review(large / "abstract-review"))
            self.assertIsNone(metrics.load_dir(large, "global-issues.json"))


if __name__ == "__main__":
    unittest.main()
