"""Batch O: a request that names no failing sentence carries the body, is not retried when empty and is skipped when large;
only program-required importance is a hard repair requirement."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research_app import workflow as app
import test_synthesize as synthesis_fixture

COUNT = 16
IDS = [f"E{i:024x}" for i in range(COUNT)]


def row(i, **fields):
    return dict(id=IDS[i], source="sources/a.txt", location=f"line {i}", quote=f"机构A预计2027年指标{i}为{i}.5%。",
                summary=f"机构A预计2027年指标{i}为{i}.5%。", original_institution="机构A", value=f"{i}.5", unit="%",
                value_literal=f"{i}.5%", reference_period="2027", indicator=f"指标{i}", geography="示例经济体",
                relevance="direct", information_type="预测/估计数据", **fields)


EVIDENCE = {eid: row(i) for i, eid in enumerate(IDS)}


def sentence(i):
    return f"机构A预计2027年指标{i}为{i}.5%"


def claim(i, cite=None):
    return dict(text=sentence(i), evidence_ids=[IDS[i if cite is None else cite]])


def draft():
    """Block 0 states facts 0 and 1 citing the wrong evidence IDs; block 1 is a heading."""
    return {"blocks": [dict(kind="paragraph", claims=[claim(0, cite=2), claim(1, cite=2)]),
                       dict(kind="heading", level=3, text="小结")]}


def defect(missing, suggested=()):
    result = app.SynthesisDefect("重要证据未写入正文", missing=missing)
    result.suggested = list(suggested)
    return result


class Progress(app.JobProgress):
    pass


class Repair:
    """targeted_repair under a scripted model that records every request."""

    def __init__(self, test, responses, *, missing=(0,), suggested=(), body=None, evidence=EVIDENCE):
        self.seen, self.queue = [], list(responses)
        self.progress = Progress()

        def generate(prompt, payload):
            self.seen.append((prompt, payload))
            self.progress.record("repair", "repair")
            return self.queue.pop(0)

        generate.run_progress = self.progress
        with TemporaryDirectory() as temp:
            self.root = Path(temp)
            try:
                self.repaired = app.targeted_repair(
                    generate, self.root, body or draft(), defect([IDS[i] for i in missing], [IDS[i] for i in suggested]),
                    evidence, synthesis_fixture.TASK, section_title="测试", attempt=0)
                self.error = None
            except ValueError as exc:
                self.repaired, self.error = None, exc
            self.rejected = [app.common.load_record(path) for path in sorted((self.root / "rejected-repairs").glob("*.json"))]


class MissingOnlyRequest(unittest.TestCase):
    def test_request_carries_body_and_literal_locations(self):
        run = Repair(self, [{"patches": [dict(block=0, claim=0, text=sentence(0), evidence_ids=[IDS[2], IDS[0]])]}])
        self.assertIsNone(run.error)
        payload = run.seen[0][1]
        self.assertEqual(payload["failing_blocks"], [])
        matched = payload["matched_blocks"]
        self.assertEqual([entry["index"] for entry in matched], [0])
        self.assertEqual(matched[0]["patchable_claims"], [0])
        self.assertEqual([claim["text"] for claim in matched[0]["claims"]], [sentence(0), sentence(1)])
        self.assertEqual(payload["missing_locations"], {IDS[0]: [{"block": 0, "claim": 0}]})
        self.assertEqual([(row["index"], row["kind"]) for row in payload["body_outline"]],
                         [(0, "paragraph"), (1, "heading")])
        self.assertEqual(payload["missing_important_evidence"], {IDS[0]: EVIDENCE[IDS[0]]["summary"]})

    def test_literal_match_patch_adds_the_citation_and_keeps_other_sentences(self):
        run = Repair(self, [{"patches": [dict(block=0, claim=0, text=sentence(0), evidence_ids=[IDS[2], IDS[0]])]}])
        blocks = run.repaired["blocks"]
        self.assertEqual(blocks[0]["claims"][0]["evidence_ids"], [IDS[2], IDS[0]])
        self.assertEqual(blocks[0]["claims"][1], draft()["blocks"][0]["claims"][1])
        self.assertEqual(blocks[1], draft()["blocks"][1])

    def test_patch_of_an_unmatched_sentence_is_rejected(self):
        patch = {"patches": [dict(block=0, claim=1, text=sentence(1), evidence_ids=[IDS[1]])]}
        run = Repair(self, [patch, patch])
        self.assertIsInstance(run.error, ValueError)
        self.assertEqual(len(run.seen), 2)

    def test_matching_is_literal_not_numeric_substring(self):
        body = {"blocks": [dict(kind="paragraph", claims=[dict(text="机构A预计2027年指标0为10.5%", evidence_ids=[IDS[2]])])]}
        run = Repair(self, [{"additions": [{"after": 0, "block": dict(kind="paragraph", claims=[claim(0)])}]}], body=body)
        self.assertEqual(run.seen[0][1]["matched_blocks"], [])
        self.assertEqual(run.seen[0][1]["missing_locations"], {})
        self.assertEqual(len(run.repaired["blocks"]), 2)

    def test_other_institution_is_not_a_match(self):
        body = {"blocks": [dict(kind="paragraph", claims=[dict(text="机构B预计2027年指标0为0.5%", evidence_ids=[IDS[2]])])]}
        run = Repair(self, [{"additions": [{"after": 0, "block": dict(kind="paragraph", claims=[claim(0)])}]}], body=body)
        self.assertEqual(run.seen[0][1]["matched_blocks"], [])

    def test_additions_alone_are_a_valid_response(self):
        run = Repair(self, [{"additions": [{"after": 1, "block": dict(kind="paragraph", claims=[claim(0)])}]}])
        self.assertEqual(len(run.repaired["blocks"]), 3)

    def test_empty_response_is_not_retried_and_is_counted_as_skipped(self):
        run = Repair(self, [{"patches": [], "replacements": [], "additions": []}, {"additions": []}])
        self.assertIsInstance(run.error, ValueError)
        self.assertEqual(len(run.seen), 1)
        self.assertEqual(run.progress.empty_repairs, 1)
        self.assertEqual(dict(run.progress.skipped_repairs), {"empty_response_not_retried": 1})
        self.assertEqual(len(run.rejected), 1)

    def test_large_missing_set_is_skipped_without_a_call(self):
        run = Repair(self, [], missing=range(app.SYNTHESIS_REPAIR_SKIP_MISSING))
        self.assertIsInstance(run.error, ValueError)
        self.assertEqual(run.seen, [])
        self.assertEqual(run.progress.calls, 0)
        self.assertEqual(dict(run.progress.skipped_repairs), {"large_missing_set": 1})

    def test_just_below_the_threshold_still_calls(self):
        run = Repair(self, [{"additions": [{"after": 1, "block": dict(kind="paragraph", claims=[claim(0)])}]}],
                     missing=range(app.SYNTHESIS_REPAIR_SKIP_MISSING - 1))
        self.assertEqual(len(run.seen), 1)
        self.assertEqual(dict(run.progress.skipped_repairs), {})

    def test_a_skip_is_counted_once_across_a_resumed_run(self):
        progress = Progress()

        def generate(prompt, payload):
            raise AssertionError("no call expected")

        generate.run_progress = progress
        with TemporaryDirectory() as temp:
            for _ in range(2):
                with self.assertRaises(ValueError):
                    app.targeted_repair(generate, Path(temp), draft(), defect(IDS[:app.SYNTHESIS_REPAIR_SKIP_MISSING]),
                                        EVIDENCE, synthesis_fixture.TASK, section_title="测试", attempt=0)
        self.assertEqual(dict(progress.skipped_repairs), {"large_missing_set": 1})

    def test_suggested_evidence_is_optional_and_capped(self):
        run = Repair(self, [{"additions": [{"after": 1, "block": dict(kind="paragraph", claims=[claim(0)])}]}],
                     missing=[0], suggested=range(3, 15))
        payload = run.seen[0][1]
        self.assertEqual(len(payload["suggested_evidence"]) + len(payload["missing_important_evidence"]),
                         app.SYNTHESIS_REPAIR_SUGGESTED_LIMIT)
        self.assertEqual(list(payload["missing_important_evidence"]), [IDS[0]])
        self.assertFalse(set(payload["suggested_evidence"]) & set(payload["missing_important_evidence"]))

    def test_request_summary_is_kept_with_the_rejected_response(self):
        run = Repair(self, [{"patches": [], "replacements": [], "additions": []}], missing=[0, 1])
        summary = run.rejected[0]["request"]
        self.assertEqual(summary["failing_blocks"], [])
        self.assertEqual(summary["missing_count"], 2)
        self.assertEqual(len(summary["feedback_hash"]), 64)

    def test_distinct_requests_with_the_same_empty_response_keep_distinct_records(self):
        empty = {"patches": [], "replacements": [], "additions": []}
        first = Repair(self, [empty], missing=[0]).rejected
        second_root = Repair(self, [empty], missing=[0, 1]).rejected
        self.assertNotEqual(first[0]["request"], second_root[0]["request"])


class EmptyFeedback(unittest.TestCase):
    def test_feedback_lists_missing_ids_and_names_additions_and_patches(self):
        body = {"blocks": [dict(kind="paragraph", claims=[claim(0), claim(1)])]}
        defect_ = app.SynthesisDefect("AI findings", blocks={0: ["同一事实重复"]})
        defect_.missing, defect_.suggested = [IDS[2]], []
        seen = []
        responses = [{}, {"patches": [dict(block=0, claim=0, text=sentence(0), evidence_ids=[IDS[0]])],
                          "additions": [{"after": 0, "block": dict(kind="paragraph", claims=[claim(2)])}]}]

        def generate(prompt, payload):
            seen.append(payload)
            return responses.pop(0)

        with TemporaryDirectory() as temp:
            app.targeted_repair(generate, Path(temp), body, defect_, EVIDENCE, synthesis_fixture.TASK,
                                section_title="测试", attempt=0)
        feedback = seen[1]["validation_feedback"]
        self.assertIn(IDS[2], feedback)
        self.assertIn(EVIDENCE[IDS[2]]["summary"], feedback)
        self.assertIn("additions", feedback)
        self.assertNotIn(") -", feedback)


class Importance(unittest.TestCase):
    def setUp(self):
        self.evidence = {eid: dict(row, relevance="direct", information_type="预测/估计数据") for eid, row in EVIDENCE.items()}
        self.books = {"sources/a.txt": {"fields": {}}}

    def validate(self, body, *, importance, evidence=None, allow_open=False):
        evidence = evidence or self.evidence
        return app.validate_draft(dict(title="t", blocks=body, abstract=[], important_evidence=list(importance),
                                       omissions={}, limitations=[]),
                                  evidence, synthesis_fixture.TASK, self.books, section_title="测试",
                                  allow_open_omissions=allow_open)

    def explanation_evidence(self):
        evidence = {eid: dict(row, relevance="direct", information_type="预测/估计数据")
                    for eid, row in list(EVIDENCE.items())[:2]}
        evidence[IDS[2]] = dict(EVIDENCE[IDS[2]], information_type="分析解释", value_literal=None, value=None, unit=None)
        return evidence

    def test_self_reported_importance_is_not_a_hard_requirement(self):
        evidence = self.explanation_evidence()
        body = [dict(kind="paragraph", claims=[claim(0), claim(1)])]
        candidate, _, revision, importance, limitations = self.validate(
            body, importance=[IDS[2]], evidence=evidence)
        self.assertEqual(candidate["dispositions"][IDS[2]]["status"], "omitted")
        notice = [text for text in candidate["limitations"] if text.startswith("未纳入重要证据")]
        self.assertEqual(len(notice), 1)
        self.assertIn("模型自报", notice[0])

    def test_program_required_missing_still_raises_with_only_required_ids(self):
        evidence = self.explanation_evidence()
        body = [dict(kind="paragraph", claims=[claim(0)])]
        with self.assertRaises(app.SynthesisDefect) as raised:
            self.validate(body, importance=[IDS[2]], evidence=evidence)
        self.assertEqual(raised.exception.missing, [IDS[1]])
        self.assertEqual(raised.exception.suggested, [IDS[2]])

    def test_required_omission_disclosure_keeps_the_existing_wording(self):
        evidence = self.explanation_evidence()
        body = [dict(kind="paragraph", claims=[claim(0)])]
        candidate, *_ = self.validate(body, importance=[], evidence=evidence, allow_open=True)
        reason = app.UNRESOLVED_OMISSION[True] + app.OMISSION_UNWRITTEN[True]
        self.assertIn(app.synthesize.omission_notice(evidence[IDS[1]], reason, True), candidate["limitations"])

    def test_audit_reports_required_and_suggested_separately(self):
        evidence = self.explanation_evidence()
        body = [dict(kind="paragraph", claims=[claim(0), claim(1)])]
        candidate, markdown, *_ = self.validate(body, importance=[IDS[2]], evidence=evidence)
        stats = app.synthesize.validate_candidate(
            candidate, app.synthesize.parse_document(markdown, zh=True), evidence, synthesis_fixture.TASK,
            body_only=True, finalizing=True)
        self.assertEqual((stats["required_important_count"], stats["required_important_included_count"],
                          stats["required_inclusion_rate"]), (2, 2, 1.0))
        self.assertEqual((stats["suggested_important_count"], stats["suggested_important_included_count"],
                          stats["suggested_inclusion_rate"]), (1, 0, 0.0))
        self.assertEqual(stats["important_count"], 3)


class SkipAudit(unittest.TestCase):
    def test_progress_counts_skips_by_reason(self):
        progress = app.JobProgress()
        progress.record_skipped_repair("large_missing_set")
        progress.record_skipped_repair("large_missing_set")
        progress.record_skipped_repair("empty_response_not_retried")
        self.assertEqual(dict(progress.skipped_repairs), {"large_missing_set": 2, "empty_response_not_retried": 1})

    def test_skips_are_reset_with_the_other_execution_counters(self):
        state = {"skipped_repairs": {"large_missing_set": 1}, "model_calls": 3, "phase": "x"}
        app.reset_execution(state, "synthesis_queued", {})
        self.assertNotIn("skipped_repairs", state)


class FailingAndMissingRequest(unittest.TestCase):
    """Batch Q: failing sentences and missing items travel in one request that can place both."""

    def test_request_with_failing_sentences_also_carries_the_outline_and_one_response_fixes_both(self):
        seen = []
        responses = [{"patches": [dict(block=0, claim=0, text=sentence(0), evidence_ids=[IDS[0]]),
                                  dict(block=0, claim=1, text=sentence(1), evidence_ids=[IDS[1]])],
                      "additions": [{"after": 1, "block": dict(kind="paragraph", claims=[claim(3)])}]}]

        def generate(prompt, payload):
            seen.append((prompt, payload))
            return responses.pop(0)

        failure = app.SynthesisDefect("x", blocks={0: ["S001: unsupported numbers in cited sentence: 0.5"]},
                                      missing=[IDS[3]])
        with TemporaryDirectory() as temp:
            repaired = app.targeted_repair(generate, Path(temp), draft(), failure, EVIDENCE,
                                           synthesis_fixture.TASK, section_title="测试", attempt=0)
        self.assertEqual(len(seen), 1)
        prompt, payload = seen[0]
        self.assertEqual(payload["failing_blocks"][0]["index"], 0)
        self.assertEqual([(row["index"], row["kind"]) for row in payload["body_outline"]],
                         [(0, "paragraph"), (1, "heading")])
        self.assertEqual(list(payload["missing_important_evidence"]), [IDS[3]])
        self.assertIn("also write every missing_important_evidence item in this same response as additions", prompt)
        self.assertEqual(len(repaired["blocks"]), 3)
        self.assertEqual(repaired["blocks"][0]["claims"][0]["evidence_ids"], [IDS[0]])


class RepeatedFailedPatch(unittest.TestCase):
    """Batch Q: a sentence that still fails after a patch is not patched again with the same text and citations."""

    def failure(self):
        rows = [dict(claim=i, statement=sentence(i), evidence_ids=[IDS[2]]) for i in (0, 1)]
        return app.SynthesisDefect("x", blocks={0: ["S001: unsupported numbers in cited sentence: 0.5"]},
                                   sentences={0: rows})

    def test_support_covers_the_numbers_of_every_failing_sentence(self):
        message = ("S002: unsupported numbers in cited sentence: 91, 2027; "
                   "S008: unsupported numbers in cited sentence: 5, 6")
        evidence = {IDS[0]: dict(EVIDENCE[IDS[0]], quote="其中2027年为91。"),
                    IDS[1]: dict(EVIDENCE[IDS[1]], quote="贡献约5个百分点，另一项超过6个百分点。")}
        self.assertEqual(sorted(app.repair_support(evidence, [message], set())), sorted(evidence))

    def test_repeat_is_rejected_marked_and_the_changed_patch_is_accepted(self):
        same = dict(block=0, claim=0, text=sentence(0), evidence_ids=[IDS[2]])
        tried = {app.patch_key(same)}
        seen = []
        responses = [{"patches": [same, dict(block=0, claim=1, text=sentence(1), evidence_ids=[IDS[1]])]},
                     {"patches": [dict(same, evidence_ids=[IDS[0]]),
                                  dict(block=0, claim=1, text=sentence(1), evidence_ids=[IDS[1]])]}]

        def generate(prompt, payload):
            seen.append(payload)
            return responses.pop(0)

        with TemporaryDirectory() as temp:
            repaired = app.targeted_repair(generate, Path(temp), draft(), self.failure(), EVIDENCE,
                                           synthesis_fixture.TASK, section_title="测试", attempt=1, tried=tried)
        self.assertEqual(len(seen), 2)
        marked = [row.get("previous_patch_failed") for row in seen[0]["failing_blocks"][0]["failing_sentences"]]
        self.assertEqual(marked, [True, None])
        self.assertIn("repeats a sentence", seen[1]["validation_feedback"])
        self.assertEqual(repaired["blocks"][0]["claims"][0]["evidence_ids"], [IDS[0]])
        self.assertIn(app.patch_key(dict(block=0, claim=1, text=sentence(1), evidence_ids=[IDS[1]])), tried)

    def test_one_unit_shares_the_tried_patches_across_its_attempts(self):
        from unittest.mock import patch
        sets = []

        def repair(generate, checkpoint, current, exc, evidence, task, *, section_title, attempt, tried):
            sets.append(tried)
            return current

        failure = self.failure()
        with patch.object(app, "stored_draft", return_value=draft()),                 patch.object(app, "validate_draft", side_effect=failure),                 patch.object(app, "targeted_repair", side_effect=repair):
            with self.assertRaises(app.SynthesisDefect):
                app.build_unit(None, Path("."), synthesis_fixture.TASK, EVIDENCE, {}, "", {}, section_title="测试")
        self.assertEqual(len(sets), app.SYNTHESIS_MAX_REPAIRS)
        self.assertTrue(all(item is sets[0] for item in sets))

    def test_table_patches_with_different_cells_are_different_patches(self):
        first = dict(block=0, claim=0, cells=["机构A", "1.5%"], evidence_ids=[IDS[1]])
        self.assertNotEqual(app.patch_key(first), app.patch_key(dict(first, cells=["机构A", "2.5%"])))
        self.assertEqual(app.patch_key(first), app.patch_key(dict(first)))

    def test_changed_table_row_with_the_same_evidence_is_not_a_repeat(self):
        table = {"blocks": [dict(kind="table", headers=["机构", "预测"],
                                 rows=[dict(cells=["机构A", "0.5%"], evidence_ids=[IDS[2]])])]}
        failed = dict(block=0, claim=0, cells=["机构A", "0.5%"], evidence_ids=[IDS[2]])
        tried = {app.patch_key(failed)}
        rows = [dict(claim=0, statement="机构A 0.5%", evidence_ids=[IDS[2]])]
        failure = app.SynthesisDefect("x", blocks={0: ["S001: unsupported numbers in cited sentence: 0.5"]},
                                      sentences={0: rows})
        seen = []

        def generate(prompt, payload):
            seen.append(payload)
            return {"patches": [dict(failed, cells=["机构A", "预测值未列示"])]}

        with TemporaryDirectory() as temp:
            repaired = app.targeted_repair(generate, Path(temp), table, failure, EVIDENCE,
                                           synthesis_fixture.TASK, section_title="测试", attempt=1, tried=tried)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0]["failing_blocks"][0]["failing_sentences"][0]["previous_patch_failed"])
        self.assertEqual(repaired["blocks"][0]["rows"][0]["cells"], ["机构A", "预测值未列示"])


if __name__ == "__main__":
    unittest.main()
