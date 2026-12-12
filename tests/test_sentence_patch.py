"""Targeted repair changes only the named sentences; every other sentence of a block stays verbatim."""
from copy import deepcopy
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
BOOKS = {"sources/a.txt": {"fields": {}}}


def claim(i, **fields):
    return dict(text=f"机构A关于研究事项 {i} 的来源陈述", evidence_ids=[IDS[i]], **fields)


def paragraph(*claims):
    return {"kind": "paragraph", "claims": list(claims)}


def broken(i):
    """A claim that cites nothing: the compilation reports it only as 'invalid string list: claim'."""
    return dict(claim(i), evidence_ids=[])


def patch(block, ordinal, i, **fields):
    return dict(block=block, claim=ordinal, text=claim(i)["text"], evidence_ids=[IDS[i]], **fields)


class SentencePatch(unittest.TestCase):
    def repair(self, draft, defect, responses, *, evidence=EVIDENCE, directory=None):
        seen, queue = [], list(responses)

        def generate(prompt, payload):
            seen.append(payload)
            return queue.pop(0)

        with TemporaryDirectory() as temp:
            root = Path(directory or temp)
            try:
                repaired = app.targeted_repair(generate, root, draft, defect, evidence,
                                               synthesis_fixture.TASK, section_title="测试", attempt=0)
            except ValueError:
                repaired = None
                self.rejected = sorted((root / "rejected-repairs").glob("*.json"))
                self.saved = sorted((root / "repairs").glob("*.json"))
                raise
            finally:
                self.payloads = seen
        return repaired

    def test_only_the_failing_sentence_changes_and_the_others_stay_verbatim(self):
        draft = {"blocks": [paragraph(claim(0, note="保留附注"), broken(1), claim(2))]}
        defect = app.SynthesisDefect("block:0: invalid string list: claim", blocks={0: ["block:0: invalid string list: claim"]})
        original = deepcopy(draft)
        repaired = self.repair(draft, defect, [{"patches": [patch(0, 1, 1)]}])
        self.assertEqual(draft, original)
        (entry,) = self.payloads[0]["failing_blocks"]
        self.assertEqual((entry["mode"], entry["patchable_claims"]), ("sentences", [1]))
        self.assertEqual([row["claim"] for row in entry["failing_sentences"]], [1])
        # A claim without citations leaves nothing to cite: the section's evidence is supplied.
        self.assertEqual(set(self.payloads[0]["evidence"]), set(IDS))
        claims = repaired["blocks"][0]["claims"]
        self.assertEqual(claims[0], original["blocks"][0]["claims"][0])
        self.assertEqual(claims[2], original["blocks"][0]["claims"][2])
        self.assertEqual(claims[1], claim(1))

    def test_patch_of_an_unnamed_sentence_is_rejected_and_requested_again(self):
        draft = {"blocks": [paragraph(claim(0), broken(1), claim(2))]}
        defect = app.SynthesisDefect("block:0: invalid string list: claim", blocks={0: ["block:0: x"]})
        repaired = self.repair(draft, defect, [{"patches": [patch(0, 0, 3)]}, {"patches": [patch(0, 1, 1)]}])
        self.assertIn("patch must name a supplied failing sentence", self.payloads[1]["validation_feedback"])
        self.assertEqual(repaired["blocks"][0]["claims"][0], claim(0))

    def test_patch_that_cannot_be_located_is_rejected_and_the_response_is_kept_for_diagnosis(self):
        draft = {"blocks": [paragraph(claim(0), broken(1))]}
        defect = app.SynthesisDefect("block:0: x", blocks={0: ["block:0: x"]})
        bad = [{"patches": [patch(5, 0, 1)]}, {"patches": [patch(0, 9, 1)]}]
        with TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "定向修复响应无效"):
                self.repair(draft, defect, bad, directory=temp)
            self.assertEqual(len(self.rejected), 2)
            self.assertEqual(self.saved, [])

    def test_several_failing_sentences_of_one_block_each_need_their_own_patch(self):
        draft = {"blocks": [paragraph(broken(0), claim(1), broken(2))]}
        defect = app.SynthesisDefect("block:0: x", blocks={0: ["block:0: x"]})
        repaired = self.repair(draft, defect, [{"patches": [patch(0, 0, 0)]},
                                               {"patches": [patch(0, 0, 0), patch(0, 2, 2)]}])
        self.assertIn("repair must patch every failing sentence: 0:2", self.payloads[1]["validation_feedback"])
        self.assertEqual(repaired["blocks"][0]["claims"], [claim(0), claim(1), claim(2)])

    def test_a_patch_may_not_name_one_sentence_twice(self):
        draft = {"blocks": [paragraph(broken(0), claim(1))]}
        defect = app.SynthesisDefect("block:0: x", blocks={0: ["block:0: x"]})
        self.repair(draft, defect, [{"patches": [patch(0, 0, 0), patch(0, 0, 0)]}, {"patches": [patch(0, 0, 0)]}])
        self.assertIn("exactly once", self.payloads[1]["validation_feedback"])

    def test_merge_refuses_a_patch_that_would_change_an_unnamed_sentence(self):
        draft = {"blocks": [paragraph(claim(0), broken(1))]}
        with self.assertRaisesRegex(ValueError, "outside the failing sentences"):
            app.apply_patches(draft, [patch(0, 0, 3)], {0: {1}})
        merged = app.apply_patches(draft, [patch(0, 1, 1)], {0: {1}})
        self.assertEqual(merged["blocks"][0]["claims"][0], draft["blocks"][0]["claims"][0])

    def test_list_items_and_table_rows_are_addressed_by_reading_order(self):
        items = {"kind": "ul", "items": [[claim(0)], [broken(1), claim(2)]]}
        table = {"kind": "table", "headers": ["机构", "内容"],
                 "rows": [dict(cells=["机构A", "甲"], evidence_ids=[IDS[0]]), dict(cells=["机构A", "乙"], evidence_ids=[])]}
        self.assertEqual(len(app.claim_slots(items)), 3)
        self.assertEqual(app.failing_claims(items, EVIDENCE, True), [1])
        self.assertEqual(app.failing_claims(table, EVIDENCE, True), [1])
        defect = app.SynthesisDefect("x", blocks={0: ["block:0: x"], 1: ["block:1: x"]})
        repaired = self.repair({"blocks": [items, table]}, defect, [{"patches": [
            patch(0, 1, 1), dict(block=1, claim=1, cells=["机构A", "乙"], evidence_ids=[IDS[1]])]}])
        self.assertEqual(repaired["blocks"][0]["items"], [[claim(0)], [claim(1), claim(2)]])
        self.assertEqual(repaired["blocks"][1]["rows"][0], table["rows"][0])
        self.assertEqual(repaired["blocks"][1]["rows"][1]["evidence_ids"], [IDS[1]])
        # A table row is shown to the model as its cells under the table headers, the shape a patch must return.
        row = self.payloads[0]["failing_blocks"][1]["claims"][1]
        self.assertEqual((row["cells"], row["headers"]), (["机构A", "乙"], ["机构", "内容"]))

    def test_a_malformed_block_is_replaced_whole_and_cannot_be_patched(self):
        draft = {"blocks": [{"kind": "invalid"}, paragraph(claim(0))]}
        defect = app.SynthesisDefect("block:0: invalid draft block kind", blocks={0: ["block:0: invalid draft block kind"]})
        repaired = self.repair(draft, defect, [{"patches": [patch(0, 0, 0)]}, {"replacements": [
            {"index": 0, "block": paragraph(claim(1))}]}])
        self.assertEqual(self.payloads[0]["failing_blocks"][0]["mode"], "block")
        self.assertEqual(repaired["blocks"], [paragraph(claim(1)), paragraph(claim(0))])

    def test_a_fault_in_a_block_level_field_replaces_the_block_as_no_sentence_is_at_fault(self):
        draft = {"blocks": [dict(paragraph(claim(0), claim(1)), note="")]}
        defect = app.SynthesisDefect("block:0: invalid plain text: note", blocks={0: ["block:0: invalid plain text: note"]})
        repaired = self.repair(draft, defect, [{"replacements": [{"index": 0, "block": paragraph(claim(0), claim(1))}]}])
        self.assertEqual(self.payloads[0]["failing_blocks"][0]["mode"], "block")
        self.assertNotIn("note", repaired["blocks"][0])

    def test_a_block_level_finding_lets_any_sentence_of_the_block_change(self):
        draft = {"blocks": [paragraph(claim(0), claim(1), claim(2))]}
        defect = app.SynthesisDefect("AI semantic review findings", blocks={0: ["同一机构两个数值未说明版本"]})
        repaired = self.repair(draft, defect, [{"patches": [patch(0, 1, 3, note="版本说明")]}])
        (entry,) = self.payloads[0]["failing_blocks"]
        self.assertEqual(entry["patchable_claims"], [0, 1, 2])
        self.assertEqual(repaired["blocks"][0]["claims"][0::2], [claim(0), claim(2)])
        self.assertEqual(repaired["blocks"][0]["claims"][1], dict(claim(3), note="版本说明"))

    def test_located_unit_carries_the_claim_order_of_its_draft_block(self):
        draft = {"title": "t", "abstract": [], "blocks": [paragraph(claim(0), dict(claim(1), text="机构A预计增长 999.9%"))]}
        with self.assertRaises(app.SynthesisDefect) as raised:
            app.validate_draft(draft, EVIDENCE, synthesis_fixture.TASK, BOOKS, section_title="测试",
                               importance=[IDS[0]], allow_open_omissions=True)
        (row,) = raised.exception.sentences[0]
        self.assertEqual(row["claim"], 1)

    def test_unchanged_patch_is_a_repair_that_changes_nothing(self):
        draft = {"blocks": [paragraph(claim(0), claim(1))]}
        defect = app.SynthesisDefect("AI semantic review findings", blocks={0: ["finding"]})
        repaired = self.repair(draft, defect, [{"patches": [patch(0, 0, 0)]}])
        self.assertEqual(repaired, draft)  # the caller treats an unchanged block as a failed repair


if __name__ == "__main__":
    unittest.main()
