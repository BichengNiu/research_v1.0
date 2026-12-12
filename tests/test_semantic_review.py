"""AI semantic findings drive bounded revision and disclosure; program checks stay mechanical."""
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research_app import workflow as app
import test_synthesize as synthesis_fixture

IDS = [f"E{i:024x}" for i in range(4)]
EVIDENCE = {eid: dict(id=eid, source="sources/a.txt", location=f"line {i}",
                      quote=f"机构A关于研究事项 {i} 的来源陈述。", summary=f"机构A关于研究事项 {i} 的来源陈述。",
                      original_institution="机构A", value=None, information_type="分析解释")
            for i, eid in enumerate(IDS)}
HEADINGS = dict(zip(IDS, ["油气产量与出口通道约束", "财政收支与外部缓冲路径", "银行体系资本与流动性", "非油产业传导与就业"]))
REVISED = "机构A关于研究事项 0 的来源陈述（该数值来自另一版本报告，证据未给出报告日期）。"


class Run:
    """One two-section synthesis under a scripted model; overrides decide the semantic findings."""

    def __init__(self, test, *, issues=None, repair=None, stale=None):
        self.calls, self.payloads = Counter(), {}
        self.test, self.issues, self.repair, self.stale = test, issues, repair, stale

    def model(self, prompt, data):
        if prompt.startswith("COLLABORATION independent"):
            self.payloads.setdefault("unit_review", data)
            return {"issues": []}
        if prompt.startswith("Plan one coherent"):
            return dict(title="研究材料", topics=["第一组判断", "第二组判断"])
        if prompt.startswith("Assign each supplied atom"):
            return {"assignments": {str(row["index"]): f'T{row["index"] // 2 + 1}' for row in data["atoms"]}}
        if prompt.startswith("Audit reviewed sections"):
            self.calls["audit"] += 1
            self.payloads["audit"] = data
            self.audit_prompt = prompt
            return {"issues": self.issues(data) if self.issues else []}
        if prompt.startswith("Each limitation was written"):
            self.calls["limitations"] += 1
            self.payloads["limitations"] = data
            return {"stale": self.stale(data) if self.stale else {}}
        if prompt.startswith("Synthesize global abstract"):
            claim = next(block for block in data["sections"][0]["blocks"] if block["kind"] == "paragraph")["claims"][0]
            return {"abstract": [{k: v for k, v in claim.items() if k in {"text", "evidence_ids"}}]}
        if prompt.startswith("Repair only the supplied failing blocks"):
            self.calls["repair"] += 1
            return self.repair(data)
        self.calls["section"] += 1
        blocks, extra = [], {}
        for n, (eid, row) in enumerate(data["evidence"].items()):
            candidate, markdown = synthesis_fixture.candidate({eid: row})
            part = synthesis_fixture.model_draft(candidate, markdown)
            blocks += [dict(kind="heading", level=2, text=HEADINGS[eid]), *part["blocks"]]
            extra = part
        return {k: v for k, v in dict(extra, blocks=blocks).items() if k not in ("title", "abstract")}

    def run(self):
        with TemporaryDirectory() as temp:
            self.candidate, self.markdown = app.large_synthesis(
                synthesis_fixture.TASK, EVIDENCE, {"sources/a.txt": {"fields": {}}}, "Synthesize all evidence",
                {"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": EVIDENCE, "feedback": []},
                app.collaboration.bounded(self.model), Path(temp))
        return self

    @staticmethod
    def sentence_location(data, eid):
        for section in data["sections"]:
            for index, block in enumerate(section["blocks"]):
                if any(eid in claim["evidence_ids"] for claim in block.get("claims", [])):
                    return section["section_index"], index
        raise AssertionError(eid)


def patch_first_claim(failing, text=None):
    claim = failing["block"]["claims"][0]
    return {"block": failing["index"], "claim": 0, "text": claim["text"] if text is None else text,
            "evidence_ids": claim["evidence_ids"]}


def replace_cited(test, eid, text):
    def repair(data):
        (failing,) = data["failing_blocks"]
        test.assertEqual(failing["mode"], "sentences")
        test.assertEqual(failing["patchable_claims"], [0])
        return {"patches": [patch_first_claim(failing, text)]}
    return repair


class SemanticReview(unittest.TestCase):
    def replay_split(self, run):
        def synthesize(root, model):
            return app.large_synthesis(
                synthesis_fixture.TASK, EVIDENCE, {"sources/a.txt": {"fields": {}}}, "Synthesize all evidence",
                {"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": EVIDENCE, "feedback": []},
                app.collaboration.bounded(model), root)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            app.common.save_record(root / "outline.json", {"title": "研究材料", "sections": [
                {"title": "同一主题", "items": [0, 1]}, {"title": "同一主题", "items": [2, 3]}]})
            first = synthesize(root, run.model)
            second = synthesize(root, lambda prompt, data: self.fail(prompt[:100]))
            self.assertEqual(first, second)
            return first

    def test_malformed_advisory_review_replays_disclosure(self):
        class MalformedReview(Run):
            def model(self, prompt, data):
                if prompt.startswith("COLLABORATION independent") and "sections" in data["draft"]:
                    return {}
                return super().model(prompt, data)

        candidate, _ = self.replay_split(MalformedReview(self))
        self.assertTrue(any("合并复核未完成" in text for text in candidate["limitations"]))

    def test_terminal_semantic_refusal_replays_disclosure(self):
        run = Run(self, issues=lambda data: [self.finding(data, IDS[0])], repair=lambda data: {})
        candidate, _ = self.replay_split(run)
        self.assertEqual(run.calls["repair"], 2)
        self.assertTrue(any("定向修复响应无效" in text for text in candidate["limitations"]))

    def test_split_replays_original_context_after_first_part_changed(self):
        run = Run(self, issues=lambda data: [self.finding(data, IDS[0])],
                  repair=replace_cited(self, IDS[0], REVISED))
        _, markdown = self.replay_split(run)
        self.assertEqual(run.calls["section"], 2)
        self.assertIn(REVISED.rstrip("。"), markdown)

    def finding(self, data, eid, **fields):
        section, block = Run.sentence_location(data, eid)
        return dict(sections=[section], block=block, type="forecast_versions", evidence_ids=[eid],
                    problem="同一机构同一期间的两个数值未说明版本或报告日期缺失", suggestion="补充版本说明", **fields)

    def test_located_finding_is_revised_through_the_bounded_repair_and_not_disclosed(self):
        run = Run(self, issues=lambda data: [self.finding(data, IDS[0])], repair=None)
        run.repair = replace_cited(self, IDS[0], REVISED)
        run.run()
        self.assertEqual(run.calls["repair"], 1)
        self.assertIn(REVISED.rstrip("。"), run.markdown)
        self.assertFalse([text for text in run.candidate["limitations"] if "版本" in text and "AI 复核" in text])
        self.assertEqual(set(run.candidate["dispositions"]), set(IDS))
        # The audit saw the sentences, the quote of every cited evidence item and the other candidates.
        self.assertIn("quote", run.payloads["audit"]["evidence"][IDS[0]])
        self.assertIn("检查", run.audit_prompt.replace("Semantic checks", "检查"))

    def test_repair_failing_program_validation_keeps_original_and_discloses_finding(self):
        def bad(data):
            (failing,) = data["failing_blocks"]
            # number absent from the evidence
            return {"patches": [patch_first_claim(failing, "机构A称增长 999.9%。")]}
        run = Run(self, issues=lambda data: [self.finding(data, IDS[0])], repair=bad).run()
        self.assertEqual(run.calls["repair"], 1)
        self.assertNotIn("999.9", run.markdown)
        self.assertIn(EVIDENCE[IDS[0]]["quote"].rstrip("。"), run.markdown)
        texts = run.candidate["limitations"]
        self.assertTrue(any(app.collaboration.OPEN_PREFIX in text and "未说明版本" in text for text in texts), texts)
        self.assertTrue(any("定向修改未通过程序校验" in text for text in texts), texts)

    def test_unchanged_repair_does_not_resolve_the_finding(self):
        def echo(data):
            return {"patches": [patch_first_claim(row) for row in data["failing_blocks"]]}
        run = Run(self, issues=lambda data: [self.finding(data, IDS[0])], repair=echo).run()
        self.assertEqual(run.calls["repair"], 1)
        texts = run.candidate["limitations"]
        self.assertTrue(any(app.collaboration.OPEN_PREFIX in text and "未说明版本" in text for text in texts), texts)
        self.assertTrue(any("未改动任何正文块" in text for text in texts), texts)

    def test_finding_without_location_is_disclosed_without_repair(self):
        run = Run(self, issues=lambda data: [dict(sections=[0], problem="正文覆盖不足")]).run()
        self.assertEqual(run.calls["repair"], 0)
        self.assertTrue(any("正文覆盖不足" in text for text in run.candidate["limitations"]))

    def test_repair_calls_are_bounded_by_the_section_limit(self):
        many = lambda data: [self.finding(data, eid) for eid in IDS]
        run = Run(self, issues=many)
        run.repair = replace_cited(self, IDS[0], REVISED)
        run.repair = lambda data: {"patches": [patch_first_claim(row) for row in data["failing_blocks"]]}
        run.run()
        self.assertLessEqual(run.calls["repair"], app.SEMANTIC_REPAIR_SECTIONS)
        self.assertEqual(run.calls["repair"], 2)  # two sections, one call each

    def test_invalid_finding_location_is_requested_again(self):
        attempts = []
        def issues(data):
            attempts.append(data["validation_feedback"])
            return [dict(sections=[0], block="3", problem="位置无效")] if len(attempts) == 1 else []
        run = Run(self, issues=issues).run()
        self.assertEqual(run.calls["audit"], 2)
        self.assertIn("block", attempts[1])

    def test_unknown_evidence_or_type_in_a_finding_is_rejected(self):
        attempts = []
        def issues(data):
            attempts.append(data["validation_feedback"])
            if len(attempts) == 1:
                return [dict(sections=[0], problem="x", evidence_ids=["E" + "f" * 24])]
            if len(attempts) == 2:
                return [dict(sections=[0], problem="x", type="invented_rule")]
            return []
        Run(self, issues=issues).run()
        self.assertEqual(len(attempts), 3)

    def test_false_positive_opinion_is_verified_and_dropped_before_disclosure(self):
        def stale(data):
            body = {row["id"]: row for row in data["body"]}
            (key,) = [k for k, text in data["limitations"].items() if "缺少可比依据" in text]
            self.assertTrue(all({"id", "text", "evidence_ids"} <= set(row) for row in body.values()))
            self.assertTrue(all("quote" in row for row in data["evidence"].values()))
            return {key: "所引证据原文已给出跨期比较"}
        run = Run(self, issues=lambda data: [dict(sections=[0], problem="某句缺少可比依据")], stale=stale).run()
        self.assertFalse(any("缺少可比依据" in text for text in run.candidate["limitations"]))
        self.assertEqual(run.calls["limitations"], 1)  # the check shares the existing consistency call

    def test_confirmed_opinion_stays_disclosed(self):
        run = Run(self, issues=lambda data: [dict(sections=[0], problem="某句缺少可比依据")]).run()
        self.assertTrue(any("缺少可比依据" in text for text in run.candidate["limitations"]))

    def test_no_opinion_keeps_the_plain_limitation_check(self):
        run = Run(self).run()
        self.assertNotIn("evidence", run.payloads["limitations"])
        self.assertEqual(run.calls["repair"], 0)

    def test_unit_review_receives_semantic_checks_and_related_candidates(self):
        values = {eid: dict(row, value_literal="5%") for eid, row in EVIDENCE.items()}
        related = app.related_candidates({IDS[0]: values[IDS[0]]}, values)
        self.assertEqual(set(related), set(IDS[1:]))
        self.assertNotIn("quote", related[IDS[1]])
        self.assertEqual(app.related_candidates({IDS[0]: EVIDENCE[IDS[0]]}, EVIDENCE), {})
        many = {f"E{i:024x}": dict(EVIDENCE[IDS[0]], value_literal="5%") for i in range(60)}
        self.assertEqual(len(app.related_candidates({IDS[0]: many[IDS[0]]}, many)), app.RELATED_CANDIDATE_LIMIT)

    def test_estimate_reserves_the_expected_semantic_repair(self):
        self.assertEqual(app.SYNTHESIS_SEMANTIC_REPAIRS, 1)
        self.assertLessEqual(app.SYNTHESIS_SEMANTIC_REPAIRS, app.SEMANTIC_REPAIR_SECTIONS)


if __name__ == "__main__":
    unittest.main()
