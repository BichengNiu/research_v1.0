"""Synthesis repair and review: sentence patches, semantic findings, global audit, abstract and missing-evidence repair."""
from collections import Counter
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from research_app import jobs as jobs_mod
from research_core import common
from research_app import host
from research_core import document
from research_app.stages.synthesis import context as context_mod
from research_app.stages.synthesis import contracts as synthesis_contracts_mod
from research_app.stages.synthesis import draft as draft_mod
from research_app.stages.synthesis import patch as patch_mod
from research_app.stages.synthesis import pipeline as pipeline_mod
from research_app.stages.synthesis import plan as plan_mod
from research_app.stages.synthesis import repair as repair_mod
from research_app.stages.synthesis import review as review_mod
from research_app.stages.synthesis import section as section_mod
from research_app.stages.synthesis import wire as wire_mod
from research_app.stages.synthesis import collaboration as collaboration_mod
from research_app import calls as calls_mod
import test_synthesize as synthesis_fixture

c = collaboration_mod

IDS = [f"E{i:024x}" for i in range(4)]
EVIDENCE = {eid: dict(id=eid, source="sources/a.txt", location=f"line {i}",
                      quote=f"机构A关于研究事项 {i} 的来源陈述。", summary=f"机构A关于研究事项 {i} 的来源陈述。",
                      original_institution="机构A", value=None, information_type="分析解释")
            for i, eid in enumerate(IDS)}
HEADINGS = dict(zip(IDS, ["油气产量与出口通道约束", "财政收支与外部缓冲路径", "银行体系资本与流动性", "非油产业传导与就业"]))
REVISED = "机构A关于研究事项 0 的来源陈述（该数值来自另一版本报告，证据未给出报告日期）。"

BOOKS = {"sources/a.txt": {"fields": {}}}


def claim(i, **fields):
    return dict(text=f"机构A关于研究事项 {i} 的来源陈述", evidence_ids=[IDS[i]], **fields)


def paragraph(*claims):
    return {"kind": "paragraph", "claims": list(claims)}


def broken(i):
    """A claim that cites nothing: the compilation reports it only as 'invalid string list: claim'."""
    return dict(claim(i), evidence_ids=[])


def sentence_fix(block, ordinal, i, **fields):
    return dict(block=block, claim=ordinal, text=claim(i)["text"], evidence_ids=[IDS[i]], **fields)


class Run:
    """One two-section synthesis under a scripted model; overrides decide the semantic findings."""

    def __init__(self, test, *, issues=None, repair=None, stale=None):
        self.calls, self.payloads = Counter(), {}
        self.test, self.issues, self.repair, self.stale = test, issues, repair, stale
        self.evidence = EVIDENCE

    def model(self, prompt, data):
        if prompt.startswith("COLLABORATION independent"):
            self.payloads.setdefault("unit_review", data)
            return {"issues": []}
        if prompt.startswith("Plan one coherent"):
            return dict(title="研究材料", topics=["第一组判断", "第二组判断"])
        if prompt.startswith("Assign each supplied atom"):
            return {"assignments": {str(group["index"]): f'T{group["atoms"][0]["index"] // 2 + 1}' for group in data["groups"]}}
        if prompt.startswith("Audit reviewed sections"):
            self.calls["audit"] += 1
            self.payloads["audit"] = data
            self.audit_prompt = prompt
            return {"issues": [dict(type='other', **row) if 'type' not in row else row
                               for row in (self.issues(data) if self.issues else [])]}
        if prompt.startswith("Verify each global review finding"):
            return {"checks": {key: {"status": "resolved", "reason": "verified against evidence"}
                               for key in data["issues"]}}
        if prompt.startswith("Check the supplied editable limitations"):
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

    def run(self, directory=None):
        with TemporaryDirectory() as temp:
            self.root = Path(directory or temp)
            self.candidate, self.markdown = pipeline_mod.run(context_mod.SynthesisContext(task=synthesis_fixture.TASK, evidence=self.evidence, books={"sources/a.txt": {"fields": {}}},
                instructions="Synthesize all evidence", payload={"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": self.evidence, "feedback": []},
                generate=calls_mod.bounded(self.model), root=self.root))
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


class Noted(Run):
    """Every section draft carries a note on its first sentence."""

    def model(self, prompt, data):
        result = super().model(prompt, data)
        for block in result.get("blocks", []):
            if block.get("claims"):
                block["claims"][0]["note"] = "报告未给出发布日期。"
        return result


def replace_cited(test, eid, text):
    def repair(data):
        (failing,) = data["failing_blocks"]
        test.assertEqual(failing["mode"], "sentences")
        test.assertEqual(failing["patchable_claims"], [0])
        return {"patches": [patch_first_claim(failing, text)]}
    return repair


class SentencePatch(unittest.TestCase):
    def repair(self, draft, defect, responses, *, evidence=EVIDENCE, directory=None):
        seen, queue = [], list(responses)

        def generate(prompt, payload):
            seen.append(payload)
            return queue.pop(0)

        with TemporaryDirectory() as temp:
            root = Path(directory or temp)
            try:
                repaired = repair_mod.targeted_repair(generate, root, draft, defect, evidence,
                                               synthesis_fixture.TASK, section_title="测试", attempt=0)
            except ValueError:
                repaired = None
                self.rejected = sorted((root / "rejected-repairs").glob("*.json"))
                self.saved = sorted((root / "repairs").glob("*.json"))
                raise
            finally:
                self.payloads = seen
        return repaired

    def test_table_note_is_repaired_at_the_block_not_the_row(self):
        table = dict(kind='table', headers=['项目', '值'],
                     rows=[dict(cells=['供给', '甲'], evidence_ids=[IDS[0]])], note='比较基期未说明')
        draft = {'blocks': [table]}
        defect = draft_mod.SynthesisDefect('table note', blocks={0: ['比较基期错误']},
                                          sentences={0: [dict(claim=None)]})
        repaired = self.repair(draft, defect, [{'note_patches': [dict(block=0, note='最近季度与上年同季度比较')]}])
        self.assertEqual(repaired['blocks'][0]['note'], '最近季度与上年同季度比较')
        self.assertEqual(repaired['blocks'][0]['rows'], table['rows'])
        self.assertEqual(self.payloads[0]['failing_blocks'][0]['note_target'], '比较基期未说明')

    def test_only_the_failing_sentence_changes_and_the_others_stay_verbatim(self):
        draft = {"blocks": [paragraph(claim(0, note="保留附注"), broken(1), claim(2))]}
        defect = draft_mod.SynthesisDefect("block:0: invalid string list: claim", blocks={0: ["block:0: invalid string list: claim"]})
        original = deepcopy(draft)
        repaired = self.repair(draft, defect, [{"patches": [sentence_fix(0, 1, 1)]}])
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

    def test_a_table_row_written_as_text_is_told_to_use_cells_even_when_it_repeats(self):
        draft = {"blocks": [{"kind": "table", "headers": ["机构", "内容"],
                             "rows": [dict(cells=["机构A", "乙"], evidence_ids=[])]}]}
        defect = draft_mod.SynthesisDefect("block:0: x", blocks={0: ["block:0: x"]})
        responses = [{"patches": [dict(block=0, claim=0, text=["机构A", "甲"], evidence_ids=[IDS[1]])]},
                     {"patches": [dict(block=0, claim=0, cells=["机构A", "丙"], evidence_ids=[IDS[1]])]}]
        payloads = []

        def generate(prompt, payload):
            payloads.append(payload)
            return responses.pop(0)

        tried = {repair_mod.patch_key(dict(cells=["机构A", "甲"], evidence_ids=[IDS[1]]))}
        with TemporaryDirectory() as temp:
            repair_mod.targeted_repair(generate, Path(temp), draft, defect, EVIDENCE, synthesis_fixture.TASK,
                                       section_title="测试", attempt=1, tried=tried)
        self.assertIn("patch must contain block, claim, cells", payloads[1]["validation_feedback"])

    def test_a_bad_note_is_deleted_or_fixed_without_counting_as_a_repeat(self):
        bad = claim(0, note="见[E1]")  # the program check refuses brackets in a note
        defect = draft_mod.SynthesisDefect("block:0: x", blocks={0: ["block:0: invalid plain text: note"]})
        for note in ("", "改好的附注。"):
            with self.subTest(note=note), TemporaryDirectory() as temp:
                # The first answer omits the note, so it would leave the sentence exactly as it already failed.
                responses = [{"patches": [sentence_fix(0, 0, 0)]}, {"patches": [sentence_fix(0, 0, 0, note=note)]}]
                payloads, tried = [], {repair_mod.patch_key(bad)}

                def generate(prompt, payload):
                    payloads.append(payload)
                    return responses.pop(0)

                repaired = repair_mod.targeted_repair(
                    generate, Path(temp), {"blocks": [paragraph(bad)]}, defect, EVIDENCE, synthesis_fixture.TASK,
                    section_title="测试", attempt=1, tried=tried)
                self.assertIn("repeats a sentence", payloads[1]["validation_feedback"])
                expected = claim(0, note=note) if note else claim(0)
                self.assertEqual(repaired["blocks"][0]["claims"], [expected])
                self.assertEqual(patch_mod.failing_claims(repaired["blocks"][0], EVIDENCE, True), [])
                self.assertIn(repair_mod.patch_key(expected), tried)

    def test_a_draft_sentence_with_a_non_string_note_is_still_repaired(self):
        defect = draft_mod.SynthesisDefect("block:0: x", blocks={0: ["block:0: invalid plain text: note"]})
        for note in ([], {}, ["附注"]):
            with self.subTest(note=note):
                draft = {"blocks": [paragraph(claim(0, note=note))]}
                repaired = self.repair(draft, defect, [{"patches": [sentence_fix(0, 0, 0, note="")]}])
                self.assertEqual(repaired["blocks"][0]["claims"], [claim(0)])

    def test_patch_of_an_unnamed_sentence_is_rejected_and_requested_again(self):
        draft = {"blocks": [paragraph(claim(0), broken(1), claim(2))]}
        defect = draft_mod.SynthesisDefect("block:0: invalid string list: claim", blocks={0: ["block:0: x"]})
        repaired = self.repair(draft, defect, [{"patches": [sentence_fix(0, 0, 3)]}, {"patches": [sentence_fix(0, 1, 1)]}])
        self.assertIn("patch must name a supplied failing sentence", self.payloads[1]["validation_feedback"])
        self.assertEqual(repaired["blocks"][0]["claims"][0], claim(0))

    def test_patch_that_cannot_be_located_is_rejected_and_the_response_is_kept_for_diagnosis(self):
        draft = {"blocks": [paragraph(claim(0), broken(1))]}
        defect = draft_mod.SynthesisDefect("block:0: x", blocks={0: ["block:0: x"]})
        bad = [{"patches": [sentence_fix(5, 0, 1)]}, {"patches": [sentence_fix(0, 9, 1)]}]
        with TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "定向修复响应无效"):
                self.repair(draft, defect, bad, directory=temp)
            self.assertEqual(len(self.rejected), 2)
            self.assertEqual(self.saved, [])

    def test_several_failing_sentences_of_one_block_each_need_their_own_patch(self):
        draft = {"blocks": [paragraph(broken(0), claim(1), broken(2))]}
        defect = draft_mod.SynthesisDefect("block:0: x", blocks={0: ["block:0: x"]})
        repaired = self.repair(draft, defect, [{"patches": [sentence_fix(0, 0, 0)]},
                                               {"patches": [sentence_fix(0, 0, 0), sentence_fix(0, 2, 2)]}])
        self.assertIn("repair must patch every failing sentence: 0:2", self.payloads[1]["validation_feedback"])
        self.assertEqual(repaired["blocks"][0]["claims"], [claim(0), claim(1), claim(2)])

    def test_a_patch_may_not_name_one_sentence_twice(self):
        draft = {"blocks": [paragraph(broken(0), claim(1))]}
        defect = draft_mod.SynthesisDefect("block:0: x", blocks={0: ["block:0: x"]})
        self.repair(draft, defect, [{"patches": [sentence_fix(0, 0, 0), sentence_fix(0, 0, 0)]}, {"patches": [sentence_fix(0, 0, 0)]}])
        self.assertIn("exactly once", self.payloads[1]["validation_feedback"])

    def test_merge_refuses_a_patch_that_would_change_an_unnamed_sentence(self):
        draft = {"blocks": [paragraph(claim(0), broken(1))]}
        with self.assertRaisesRegex(ValueError, "outside the failing sentences"):
            patch_mod.apply_patches(draft, [sentence_fix(0, 0, 3)], {0: {1}})
        merged = patch_mod.apply_patches(draft, [sentence_fix(0, 1, 1)], {0: {1}})
        self.assertEqual(merged["blocks"][0]["claims"][0], draft["blocks"][0]["claims"][0])

    def test_list_items_and_table_rows_are_addressed_by_reading_order(self):
        items = {"kind": "ul", "items": [[claim(0)], [broken(1), claim(2)]]}
        table = {"kind": "table", "headers": ["机构", "内容"],
                 "rows": [dict(cells=["机构A", "甲"], evidence_ids=[IDS[0]]), dict(cells=["机构A", "乙"], evidence_ids=[])]}
        self.assertEqual(len(patch_mod.claim_slots(items)), 3)
        self.assertEqual(patch_mod.failing_claims(items, EVIDENCE, True), [1])
        self.assertEqual(patch_mod.failing_claims(table, EVIDENCE, True), [1])
        defect = draft_mod.SynthesisDefect("x", blocks={0: ["block:0: x"], 1: ["block:1: x"]})
        repaired = self.repair({"blocks": [items, table]}, defect, [{"patches": [
            sentence_fix(0, 1, 1), dict(block=1, claim=1, cells=["机构A", "乙"], evidence_ids=[IDS[1]])]}])
        self.assertEqual(repaired["blocks"][0]["items"], [[claim(0)], [claim(1), claim(2)]])
        self.assertEqual(repaired["blocks"][1]["rows"][0], table["rows"][0])
        self.assertEqual(repaired["blocks"][1]["rows"][1]["evidence_ids"], [IDS[1]])
        # A table row is shown to the model as its cells under the table headers, the shape a patch must return.
        row = self.payloads[0]["failing_blocks"][1]["claims"][1]
        self.assertEqual((row["cells"], row["headers"]), (["机构A", "乙"], ["机构", "内容"]))
        self.assertNotIn("text", row)

    def test_a_malformed_block_is_replaced_whole_and_cannot_be_patched(self):
        draft = {"blocks": [{"kind": "invalid"}, paragraph(claim(0))]}
        defect = draft_mod.SynthesisDefect("block:0: invalid draft block kind", blocks={0: ["block:0: invalid draft block kind"]})
        repaired = self.repair(draft, defect, [{"patches": [sentence_fix(0, 0, 0)]}, {"replacements": [
            {"index": 0, "block": paragraph(claim(1))}]}])
        self.assertEqual(self.payloads[0]["failing_blocks"][0]["mode"], "block")
        self.assertEqual(repaired["blocks"], [paragraph(claim(1)), paragraph(claim(0))])

    def test_a_fault_in_a_block_level_field_replaces_the_block_as_no_sentence_is_at_fault(self):
        draft = {"blocks": [dict(paragraph(claim(0), claim(1)), note="")]}
        defect = draft_mod.SynthesisDefect("block:0: invalid plain text: note", blocks={0: ["block:0: invalid plain text: note"]})
        repaired = self.repair(draft, defect, [{"replacements": [{"index": 0, "block": paragraph(claim(0), claim(1))}]}])
        self.assertEqual(self.payloads[0]["failing_blocks"][0]["mode"], "block")
        self.assertNotIn("note", repaired["blocks"][0])

    def test_a_block_level_finding_lets_any_sentence_of_the_block_change(self):
        draft = {"blocks": [paragraph(claim(0), claim(1), claim(2))]}
        defect = draft_mod.SynthesisDefect("AI semantic review findings", blocks={0: ["同一机构两个数值未说明版本"]})
        repaired = self.repair(draft, defect, [{"patches": [sentence_fix(0, 1, 3, note="版本说明")]}])
        (entry,) = self.payloads[0]["failing_blocks"]
        self.assertEqual(entry["patchable_claims"], [0, 1, 2])
        self.assertEqual(repaired["blocks"][0]["claims"][0::2], [claim(0), claim(2)])
        self.assertEqual(repaired["blocks"][0]["claims"][1], dict(claim(3), note="版本说明"))

    def test_located_unit_carries_the_claim_order_of_its_draft_block(self):
        draft = {"title": "t", "abstract": [], "blocks": [paragraph(claim(0), dict(claim(1), text="机构A预计增长 999.9%"))]}
        with self.assertRaises(draft_mod.SynthesisDefect) as raised:
            draft_mod.validate_draft(draft, EVIDENCE, synthesis_fixture.TASK, BOOKS, section_title="测试",
                               importance=[IDS[0]], allow_open_omissions=True)
        (row,) = raised.exception.sentences[0]
        self.assertEqual(row["claim"], 1)

    def test_unchanged_patch_is_a_repair_that_changes_nothing(self):
        draft = {"blocks": [paragraph(claim(0), claim(1))]}
        defect = draft_mod.SynthesisDefect("AI semantic review findings", blocks={0: ["finding"]})
        repaired = self.repair(draft, defect, [{"patches": [sentence_fix(0, 0, 0)]}])
        self.assertEqual(repaired, draft)  # the caller treats an unchanged block as a failed repair


class GlobalRepairRegression(unittest.TestCase):
    def setUp(self):
        self.row = dict(cells=['exports', '10'], evidence_ids=[IDS[0]], note='consumption 20; steel 30.')
        self.draft = {'blocks': [dict(kind='table', headers=['item', 'value'], rows=[self.row], note='source')]}
        self.defect = draft_mod.SynthesisDefect('finding', blocks={0: ['source and scope']},
                                                sentences={0: [dict(claim=0)]})

    def test_migration_only_to_located_table_and_adjacent_paragraph(self):
        response = {'patches': [dict(block=0, claim=0, cells=['exports', '10'],
                                     evidence_ids=[IDS[0]], note='')],
                    'note_patches': [dict(block=0, note='source and scope')],
                    'additions': [dict(after=0, block=paragraph(claim(1)))]}
        seen = []
        def model(prompt, payload):
            seen.append((prompt, payload))
            return response
        with TemporaryDirectory() as temp:
            result = repair_mod.targeted_repair(model, Path(temp), self.draft, self.defect,
                EVIDENCE, synthesis_fixture.TASK, section_title='item', attempt=0, advisory=True, migration=True,
                additional_evidence=[IDS[1]])
        self.assertIn(IDS[1], seen[0][1]['evidence'])
        self.assertIn('move content from a located table row note', seen[0][0])
        self.assertEqual(result['blocks'][1], paragraph(claim(1)))
        self.assertEqual(result['blocks'][0]['note'], 'source and scope')
        self.assertNotIn('note', result['blocks'][0]['rows'][0])
        bad = deepcopy(response)
        bad['additions'][0]['after'] = -1
        with TemporaryDirectory() as temp, self.assertRaises(ValueError):
            repair_mod.targeted_repair(lambda *_: bad, Path(temp), self.draft, self.defect,
                EVIDENCE, synthesis_fixture.TASK, section_title='item', attempt=0, advisory=True, migration=True)

    def test_per_issue_verification_does_not_use_number_disappearance_as_a_verdict(self):
        before = self.draft
        after = {'blocks': [dict(self.draft['blocks'][0], rows=[dict(self.row, note='')])]}
        issues = [dict(problem='review the original finding', evidence_ids=[IDS[0]]),
                  dict(problem='duplicate fact already present elsewhere', evidence_ids=[IDS[0]]),
                  dict(problem='missing content needs review', evidence_ids=[IDS[1]])]
        seen = []
        def model(prompt, payload):
            seen.append(payload)
            return {'checks': {'0': {'status': 'resolved', 'reason': 'source shows the value was incorrect'},
                               '1': {'status': 'resolved', 'reason': 'duplicate retained elsewhere'}}}
        with TemporaryDirectory() as temp:
            ctx = SimpleNamespace(root=Path(temp), task=synthesis_fixture.TASK, evidence=EVIDENCE, generate=model)
            self.assertEqual(pipeline_mod.verify_global_repairs(ctx, 0, before, after, issues, [0, 1, 2]), {0, 1})
            self.assertEqual(pipeline_mod.verify_global_repairs(ctx, 0, before, after, issues, [0, 1, 2]), {0, 1})
        self.assertEqual(len(seen), 1)
        self.assertEqual(set(seen[0]['issues']), {'0', '1', '2'})
        self.assertEqual(seen[0]['before'], before['blocks'])
        self.assertEqual(seen[0]['after'], after['blocks'])
        self.assertIn(IDS[1], seen[0]['evidence'])

    def test_limitations_scope_revision_preserves_retained_open_finding(self):
        seen = []
        def model(prompt, data):
            seen.append((prompt, data))
            return {'stale': {}, 'revised': {'2': 'source applicability to region is unknown'}}
        with TemporaryDirectory() as temp:
            result = review_mod.current_limitations(['coverage of the entire region is unknown'], [], model,
                        Path(temp) / 'limitations.json', evidence=EVIDENCE, retained=['open finding'])
        self.assertEqual(result, ['source applicability to region is unknown'])
        self.assertEqual(seen[0][1]['retained_keys'], ['1'])
        self.assertIn('full uncertainty', seen[0][0])

    def test_changed_limitation_context_invalidates_only_its_checkpoint(self):
        calls = []
        def model(prompt, data):
            calls.append(data)
            return {'stale': {}}
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'limitations.json'
            review_mod.current_limitations(['scope'], [], model, path, evidence=EVIDENCE)
            first = common.load_record(path)['identity']
            review_mod.current_limitations(['scope'], [], model, path, evidence=EVIDENCE)
            self.assertEqual(len(calls), 1)
            review_mod.current_limitations(['scope'], [], model, path, evidence=EVIDENCE, retained=['open'])
            self.assertEqual(len(calls), 2)
            self.assertNotEqual(first, common.load_record(path)['identity'])


class SemanticReview(unittest.TestCase):
    def replay_split(self, run):
        def synthesize(root, model):
            return pipeline_mod.run(context_mod.SynthesisContext(task=synthesis_fixture.TASK, evidence=EVIDENCE, books={"sources/a.txt": {"fields": {}}},
                instructions="Synthesize all evidence", payload={"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": EVIDENCE, "feedback": []},
                generate=calls_mod.bounded(model), root=root))

        with TemporaryDirectory() as temp:
            root = Path(temp)
            common.save_record(root / "outline.json", {"title": "研究材料", "sections": [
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
        return dict(sections=[section], block=block, claim=0, type="forecast_versions", evidence_ids=[eid],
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

    def test_missing_verification_is_disclosed_and_reaches_abstract(self):
        class MissingVerification(Run):
            def model(self, prompt, data):
                if prompt.startswith('Verify each global review finding'):
                    return {'checks': {}}
                if prompt.startswith('Synthesize global abstract'):
                    self.payloads['abstract'] = data
                return super().model(prompt, data)
        run = MissingVerification(self, issues=lambda data: [self.finding(data, IDS[0])],
                                  repair=replace_cited(self, IDS[0], REVISED)).run()
        self.assertTrue(any(collaboration_mod.OPEN_PREFIX in text for text in run.candidate['limitations']))
        self.assertTrue(run.payloads['abstract']['unresolved_review_findings'])
        self.assertTrue(run.payloads['limitations']['retained_keys'])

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
        self.assertTrue(any(collaboration_mod.OPEN_PREFIX in text and "未说明版本" in text for text in texts), texts)
        self.assertTrue(any("定向修改未通过程序校验" in text for text in texts), texts)

    def test_unchanged_repair_does_not_resolve_the_finding(self):
        def echo(data):
            return {"patches": [patch_first_claim(row) for row in data["failing_blocks"]]}
        run = Run(self, issues=lambda data: [self.finding(data, IDS[0])], repair=echo).run()
        self.assertEqual(run.calls["repair"], 1)
        texts = run.candidate["limitations"]
        self.assertTrue(any(collaboration_mod.OPEN_PREFIX in text and "未说明版本" in text for text in texts), texts)
        self.assertTrue(any("未改动任何正文块" in text for text in texts), texts)

    def test_a_repair_that_only_changes_a_note_resolves_the_finding(self):
        def noted(data):
            return {"patches": [dict(patch_first_claim(row), note="报告未给出发布日期。")
                                for row in data["failing_blocks"]]}
        run = Run(self, issues=lambda data: [self.finding(data, IDS[0])], repair=noted).run()
        self.assertIn("报告未给出发布日期", str(run.candidate["notes"]))
        texts = run.candidate["limitations"]
        self.assertFalse([text for text in texts if collaboration_mod.OPEN_PREFIX in text], texts)

    def test_a_patch_that_only_omits_the_note_keeps_it_and_leaves_the_finding_open(self):
        def echo(data):
            return {"patches": [patch_first_claim(row) for row in data["failing_blocks"]]}
        run = Noted(self, issues=lambda data: [self.finding(data, IDS[0])], repair=echo).run()
        self.assertEqual(run.calls["repair"], 1)
        self.assertEqual([row["text"] for row in run.candidate["notes"]], ["报告未给出发布日期。"] * len(IDS))
        texts = run.candidate["limitations"]
        self.assertTrue(any(collaboration_mod.OPEN_PREFIX in text and "未说明版本" in text for text in texts), texts)

    def test_an_explicitly_deleted_note_resolves_the_finding(self):
        def drop(data):
            return {"patches": [dict(patch_first_claim(row), note="") for row in data["failing_blocks"]]}
        run = Noted(self, issues=lambda data: [self.finding(data, IDS[0])], repair=drop).run()
        self.assertEqual(len(run.candidate["notes"]), len(IDS) - 1)
        texts = run.candidate["limitations"]
        self.assertFalse([text for text in texts if collaboration_mod.OPEN_PREFIX in text], texts)

    def test_finding_without_location_is_disclosed_without_repair(self):
        run = Run(self, issues=lambda data: [dict(sections=[0], problem="正文覆盖不足")]).run()
        self.assertEqual(run.calls["repair"], 0)
        self.assertTrue(any("正文覆盖不足" in text for text in run.candidate["limitations"]))

    def test_repair_calls_batch_located_findings_by_section(self):
        many = lambda data: [self.finding(data, eid) for eid in IDS]
        run = Run(self, issues=many)
        run.repair = replace_cited(self, IDS[0], REVISED)
        run.repair = lambda data: {"patches": [patch_first_claim(row) for row in data["failing_blocks"]]}
        run.run()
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

    def test_open_findings_are_disclosed_individually_even_with_identical_text(self):
        problem = "正文未列出任何可比依据"
        run = Run(self, issues=lambda data: [dict(sections=[0], problem=problem)] * 2).run()
        notes = [text for text in run.candidate["limitations"] if problem in text]
        self.assertEqual(len(notes), 2)
        self.assertEqual(len(set(notes)), 2)
        self.assertTrue(any(problem in text for text in run.payloads.get("limitations", {}).get("limitations", {}).values()))

    def test_confirmed_opinion_stays_disclosed(self):
        run = Run(self, issues=lambda data: [dict(sections=[0], problem="某句缺少可比依据")]).run()
        self.assertTrue(any("缺少可比依据" in text for text in run.candidate["limitations"]))

    def test_no_opinion_keeps_the_plain_limitation_check(self):
        run = Run(self).run()
        self.assertIn("evidence", run.payloads["limitations"])
        self.assertEqual(run.calls["repair"], 0)

    def test_unit_review_receives_semantic_checks_and_related_candidates(self):
        values = {eid: dict(row, value_literal="5%") for eid, row in EVIDENCE.items()}
        related = context_mod.related_candidates({IDS[0]: values[IDS[0]]}, values)
        self.assertEqual(set(related), set(IDS[1:]))
        self.assertNotIn("quote", related[IDS[1]])
        self.assertEqual(context_mod.related_candidates({IDS[0]: EVIDENCE[IDS[0]]}, EVIDENCE), {})
        many = {f"E{i:024x}": dict(EVIDENCE[IDS[0]], value_literal="5%") for i in range(60)}
        self.assertEqual(len(context_mod.related_candidates({IDS[0]: many[IDS[0]]}, many)), synthesis_contracts_mod.RELATED_CANDIDATE_LIMIT)

    def test_estimate_reserves_the_expected_semantic_repair(self):
        self.assertEqual(synthesis_contracts_mod.SYNTHESIS_SEMANTIC_REPAIRS, 1)


ABSTRACT_EVIDENCE = deepcopy(EVIDENCE)
ABSTRACT_EVIDENCE[IDS[0]].update(quote="机构A预计2027年增长7.7%。", summary="机构A预计2027年增长7.7%。")
SUPPORTED = {"text": "机构A预计2027年增长7.7%", "evidence_ids": [IDS[0]]}
UNSUPPORTED = {"text": "机构A预计2027年增长7.7%", "evidence_ids": [IDS[1]]}


class Scripted(Run):
    """Run with a scripted abstract, global audit and recorded prompts; keeps its checkpoint directory."""

    def __init__(self, test, *, abstract=None, **kwargs):
        super().__init__(test, **kwargs)
        self.evidence = ABSTRACT_EVIDENCE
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

    def attempt(self, directory):
        """Run to the end; keep the checkpoint files and report the blocking error, if any."""
        self.error = None
        try:
            self.run(directory)
        except ValueError as exc:
            self.error = exc
        return self

    def rejected(self):
        return [common.load_record(path) for path in sorted((self.root / "rejected-repairs").glob("*.json"))]



class GlobalReviewBlock(unittest.TestCase):
    def issue(self, **fields):
        return {**dict(sections=[0], problem="同一事实在两节重复叙述"), **fields}

    def test_legacy_receipt_follows_abstract_protocol_and_preserves_integrity(self):
        def abstract(index):
            def select(data):
                block = next(b for b in data['sections'][index]['blocks'] if b.get('kind') == 'paragraph')
                return [{k: v for k, v in block['claims'][0].items() if k in {'text', 'evidence_ids'}}]
            return select

        with TemporaryDirectory() as temp:
            run = Scripted(self, abstract=abstract(0)).run(temp)
            path = run.root / 'mapping.json'
            legacy = common.load_record(path)
            legacy.pop('abstract_identity')
            common.save_record(path, legacy, overwrite=True)
            before_sections = [p.read_bytes() for p in sorted(run.root.glob('section-*.json'))]
            calls = run.calls.copy()
            original = deepcopy(run.candidate['abstract'])
            run.abstract = abstract(1)
            with patch.object(collaboration_mod, 'SYNTHESIS_ABSTRACT_PROTOCOL', 'changed-abstract-protocol'):
                run.run(temp)
                self.assertNotEqual(run.candidate['abstract'], original)
                self.assertEqual(run.calls['section'], calls['section'])
                self.assertEqual(run.calls['audit'], calls['audit'])
                self.assertEqual([p.read_bytes() for p in sorted(run.root.glob('section-*.json'))], before_sections)
                updated = common.load_record(path)
                self.assertEqual(len(list((run.root / 'mapping-revisions').glob('*.json'))), 1)
                count = run.calls.copy()
                run.run(temp)
                self.assertEqual(run.calls, count)
                corrupt = dict(updated, draft_hash='0' * 64)
                common.save_record(path, corrupt, overwrite=True)
                with self.assertRaisesRegex(collaboration_mod.CheckpointCorrupt, '分节合并凭据与实际稿件不一致'):
                    run.run(temp)
                common.save_record(path, updated, overwrite=True)
            run.abstract = abstract(0)
            old_path = next((run.root / 'mapping-revisions').glob('*.json'))
            old_receipt = common.load_record(old_path)
            common.save_record(old_path, dict(old_receipt, draft_hash='0' * 64), overwrite=True)
            with self.assertRaisesRegex(collaboration_mod.CheckpointCorrupt, '分节合并凭据与实际稿件不一致'):
                run.run(temp)
            common.save_record(old_path, old_receipt, overwrite=True)
            run.run(temp)
            self.assertEqual(run.candidate['abstract'], original)
            current = common.load_record(path)
            common.save_record(path, dict(current, section_hashes=['0' * 64]), overwrite=True)
            with self.assertRaisesRegex(collaboration_mod.CheckpointCorrupt, '分节合并凭据与实际稿件不一致'):
                run.run(temp)

    def test_ambiguous_legacy_receipt_does_not_accept_changed_draft(self):
        with TemporaryDirectory() as temp:
            run = Scripted(self).run(temp)
            path = run.root / 'mapping.json'
            legacy = common.load_record(path)
            legacy.pop('abstract_identity')
            common.save_record(path, legacy, overwrite=True)
            extra = run.root / 'abstract-review' / ('f' * 64) / 'receipt.json'
            common.save_record(extra, {'identity': 'f' * 64})
            run.abstract = lambda data: [{k: v for k, v in next(
                block for block in data['sections'][1]['blocks'] if block.get('kind') == 'paragraph')['claims'][0].items()
                if k in {'text', 'evidence_ids'}}]
            with patch.object(collaboration_mod, 'SYNTHESIS_ABSTRACT_PROTOCOL', 'changed-abstract-protocol'):
                with self.assertRaisesRegex(collaboration_mod.CheckpointCorrupt, '分节合并凭据与实际稿件不一致'):
                    run.run(temp)

    def test_planning_receives_evidence_geography_and_title_scope_instruction(self):
        evidence = {IDS[0]: dict(EVIDENCE[IDS[0]], geography='unknown')}
        received = []
        def model(prompt, payload):
            received.append((prompt, payload))
            return {'title': '电力供需', 'topics': ['供给']}
        with TemporaryDirectory() as temp:
            ctx = context_mod.SynthesisContext(task={}, evidence=evidence, books={}, instructions='',
                    payload={'task': {'objective': '英国电力供需'}, 'scope': '英国'},
                    generate=model, root=Path(temp))
            plan_mod.synthesis_outline(ctx, Path(temp) / 'outline.json')
        self.assertEqual(received[0][1]['atoms'][0]['geography'], 'unknown')
        self.assertIn('not proof of the evidence', received[0][0])
        self.assertIn('neutral or explicitly qualified title', received[0][0])
        self.assertIn('do not narrow it', synthesis_contracts_mod.ABSTRACT_CLAIMS_RULE)

    def test_table_note_issue_is_dispatched_and_read_back_at_the_block(self):
        table = dict(kind='table', headers=['项目', '值'],
                     rows=[dict(cells=['供给', '甲'], evidence_ids=[IDS[0]])], note='比较基期未说明')
        section = {'draft': {'blocks': [table]}, 'candidate': {'dispositions': {IDS[0]: {}}}}
        issue = dict(sections=[0], block=0, claim=None, type='other', problem='表注比较基期错误')
        for change_note, expected in ((True, {0}), (False, set())):
            revised = deepcopy(section['draft'])
            if change_note:
                revised['blocks'][0]['note'] = '最近季度与上年同季度比较'
            else:
                revised['blocks'][0]['rows'][0]['note'] = '同比'
            with TemporaryDirectory() as temp, \
                 patch.object(pipeline_mod, 'generate_repair', return_value=revised) as generate, \
                 patch.object(section_mod, 'revalidated', side_effect=lambda ctx, draft, section, **kw: dict(section, draft=draft)), \
                 patch.object(pipeline_mod, 'merged_validation', return_value='merged'), \
                 patch.object(pipeline_mod, 'save_sections'), \
                 patch.object(pipeline_mod, 'verify_global_repairs', return_value=expected):
                _, _, resolved = pipeline_mod.apply_audit(SimpleNamespace(root=Path(temp)),
                    {'sections': [{'title': '供给'}]}, [deepcopy(section)], 'merged', [issue], [])
            self.assertEqual(generate.call_count, 1)
            self.assertEqual(resolved, expected)

    def test_same_source_definitions_reach_a_section_that_does_not_cite_them(self):
        row = lambda eid, **fields: dict(EVIDENCE[eid], **{'report_label': '工作簿', **fields})
        subset = {IDS[0]: row(IDS[0], relevance='direct', value=1)}
        definition = dict(relevance='direct', value=None, quote='最近季度与上年同季度比较', location='Notes!A3:B3')
        evidence = {**subset, 'E' + 'a' * 24: row(IDS[1], **definition),
                    'E' + 'b' * 24: row(IDS[1], **definition),
                    'E' + 'c' * 24: row(IDS[1], relevance='necessary_context', value=4, quote='每年计算一次'),
                    'E' + 'd' * 24: row(IDS[1], relevance='direct', value=9, quote='另一节的数据行'),
                    'E' + 'e' * 24: row(IDS[1], relevance='indirect', value=None, quote='间接背景'),
                    'E' + 'f' * 24: row(IDS[2], source='other', relevance='necessary_context')}
        rows = section_mod.source_necessary_context(evidence, subset)
        self.assertEqual([item['quote'] for item in rows], ['最近季度与上年同季度比较', '每年计算一次'])
        self.assertEqual(rows[0], dict(source=EVIDENCE[IDS[1]]['source'], report_label='工作簿',
                                       location='Notes!A3:B3', quote='最近季度与上年同季度比较'))
        sent = []
        wire_mod.compact_synthesis_call('Write', {'evidence': subset, 'necessary_source_context': rows},
                                        generate=lambda prompt, data: sent.append(data) or {})
        self.assertEqual({item['source'] for item in sent[0]['necessary_source_context']},
                         {sent[0]['evidence']['@E1']['source']})

    def test_abstract_writer_is_told_which_statements_remain_disputed(self):
        problem = '把编制方法写成了表格展示的行列'
        run = Scripted(self, issues=lambda data: [self.issue(problem=problem, type='other')]).run()
        prompt, data = next((prompt, data) for prompt, data in run.prompts
                            if prompt.startswith('Synthesize global abstract'))
        self.assertTrue(any(problem in text for text in data['unresolved_review_findings']),
                        data['unresolved_review_findings'])
        self.assertIn('quote', data['evidence'][IDS[0]])
        self.assertIn('location', data['evidence'][IDS[0]])
        self.assertIn('unresolved_review_findings', prompt)
        self.assertIn('do not carry the disputed assertion into the abstract', prompt)
        limitations = run.payloads['limitations']
        self.assertEqual(limitations['task'], synthesis_fixture.TASK)
        self.assertTrue(limitations['sections'])
        self.assertIn('location', limitations['evidence'][IDS[0]])

    def test_out_of_range_block_is_unlocated_but_the_finding_is_kept_and_disclosed(self):
        for block in (99, -1):
            run = Scripted(self, issues=lambda data: [self.issue(block=block, type="other")]).run()
            self.assertEqual(run.calls["repair"], 0)
            self.assertEqual(run.calls["audit"], 1)
            self.assertTrue(any("同一事实在两节重复叙述" in text for text in run.candidate["limitations"]),
                            run.candidate["limitations"])

    def test_valid_block_still_drives_the_located_repair(self):
        def finding(data):
            section, block = Run.sentence_location(data, IDS[1])
            return [self.issue(sections=[section], block=block, claim=0, type="forecast_versions", evidence_ids=[IDS[1]])]
        run = Scripted(self, issues=finding, repair=lambda data: {"patches": [
            patch_first_claim(data["failing_blocks"][0], "机构A关于研究事项 1 的来源陈述（已补充版本说明）。")]}).run()
        self.assertEqual(run.calls["repair"], 1)

    def test_a_non_integer_block_or_missing_field_is_still_rejected_and_kept_for_diagnosis(self):
        for bad in (dict(sections=[0], block="3", problem="x"), dict(sections=[0])):
            with TemporaryDirectory() as temp:
                run = Scripted(self, issues=lambda data: [bad]).attempt(temp)
                self.assertIsNone(run.error)
                self.assertTrue(any('全局审查输出未通过格式校验' in text for text in run.candidate['limitations']))
                self.assertEqual(run.calls["audit"], 3)
                records = run.rejected()
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["stage"], "global-audit")
                self.assertEqual(records[0]["response"], {"issues": [dict(type='other', **bad)]})
                self.assertTrue(records[0]["reason"])


class AbstractRepair(unittest.TestCase):
    def test_empty_citation_receives_included_source_anchors_and_remains_invalid_until_fixed(self):
        empty = {'text': '机构A预计2027年增长7.7%', 'evidence_ids': []}
        with self.assertRaisesRegex(ValueError, 'requires at least one included evidence ID'):
            repair_mod.abstract_claim_errors([empty], ABSTRACT_EVIDENCE, set(IDS), True, ())
        requests = []
        def model(prompt, payload):
            requests.append(payload)
            return {'patches': [dict(claim=0, **SUPPORTED)]}
        with TemporaryDirectory() as temp:
            result = repair_mod.repair_global_abstract(model, Path(temp), [empty], ABSTRACT_EVIDENCE,
                                                       set(IDS), True, ())
        self.assertEqual(set(requests[0]['evidence']), set(IDS))
        self.assertIn('quote', requests[0]['evidence'][IDS[0]])
        repair_mod.abstract_claim_errors(result, ABSTRACT_EVIDENCE, set(IDS), True, ())

    def test_refused_abstract_patch_is_not_requested_again(self):
        with TemporaryDirectory() as temp:
            args = Path(temp), [UNSUPPORTED], EVIDENCE, set(IDS), True, ()
            calls = []
            self.assertIsNone(repair_mod.repair_global_abstract(lambda *args: calls.append(args) or {}, *args))
            self.assertEqual(len(calls), 1)
            self.assertIsNone(repair_mod.repair_global_abstract(lambda *args: self.fail("unexpected retry"), *args))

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
            self.assertIsNone(run.error)
            self.assertEqual(run.candidate['abstract'], '')
            self.assertTrue(any('88.8' in text and '扣下' in text for text in run.candidate['limitations']))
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
            self.assertIsNone(run.error)
            self.assertIn(good['text'], run.candidate['abstract'])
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
            self.assertIsNone(run.error)
            self.assertTrue(any('局限一致性复核未完成' in text for text in run.candidate['limitations']))
            rows = [row for row in run.rejected() if row["stage"] == "limitations"]
            self.assertTrue(rows)
            self.assertEqual(rows[0]["response"], {"stale": {"99": "不存在的条目"}})
            self.assertIn("stale", rows[0]["reason"])


class EmptyRepairFeedback(unittest.TestCase):
    def repair(self, responses, *, replayed=False):
        draft = {"blocks": [paragraph(claim(0), broken(1))]}
        defect = draft_mod.SynthesisDefect("block:0: x", blocks={0: ["block:0: x"]})
        seen, queue, empties = [], list(responses), []

        class Progress(jobs_mod.JobProgress):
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
            repaired = repair_mod.targeted_repair(generate, Path(temp), draft, defect, EVIDENCE,
                                           synthesis_fixture.TASK, section_title="测试", attempt=0)
            rejected = list((Path(temp) / "rejected-repairs").glob("*.json"))
            records = [common.load_record(path) for path in rejected]
        return repaired, seen, progress, records

    def test_empty_response_gets_explicit_feedback_and_is_counted(self):
        for empty in ({}, {"patches": []}, {"patches": [], "replacements": [], "additions": []}):
            repaired, seen, progress, records = self.repair([empty, {"patches": [sentence_fix(0, 1, 1)]}])
            feedback = seen[1]["validation_feedback"]
            self.assertIn("at least one patch", feedback)
            self.assertIn("0:1", feedback)  # the failing sentence is named
            self.assertIn(IDS[0], feedback)  # and the evidence it may cite
            self.assertEqual(progress.empty_repairs, 1)
            self.assertEqual(repaired["blocks"][0]["claims"][1], claim(1))
            self.assertEqual([row["stage"] for row in records], ["repair"])
            self.assertEqual(records[0]["response"], empty)

    def test_an_empty_response_replayed_from_the_cache_is_not_counted_again(self):
        _, seen, progress, _ = self.repair([{}, {"patches": [sentence_fix(0, 1, 1)]}], replayed=True)
        self.assertIn("at least one patch", seen[1]["validation_feedback"])
        self.assertEqual((progress.calls, progress.empty_repairs), (0, 0))

    def test_non_empty_rejection_is_not_counted_as_empty(self):
        _, seen, progress, _ = self.repair([{"patches": [sentence_fix(5, 0, 1)]}, {"patches": [sentence_fix(0, 1, 1)]}])
        self.assertNotIn("at least one patch", seen[1]["validation_feedback"])
        self.assertEqual(progress.empty_repairs, 0)

    def test_the_count_is_exposed_next_to_the_call_counts(self):
        progress = jobs_mod.JobProgress()
        progress.record_empty_repair()
        progress.record_empty_repair()
        self.assertEqual(progress.empty_repairs, 2)


WIDE_COUNT = 16
WIDE_IDS = [f"E{i:024x}" for i in range(WIDE_COUNT)]


def wide_row(i, **fields):
    return dict(id=WIDE_IDS[i], source="sources/a.txt", location=f"line {i}", quote=f"机构A预计2027年指标{i}为{i}.5%。",
                summary=f"机构A预计2027年指标{i}为{i}.5%。", original_institution="机构A", value=f"{i}.5", unit="%",
                value_literal=f"{i}.5%", reference_period="2027", indicator=f"指标{i}", geography="示例经济体",
                relevance="direct", information_type="预测/估计数据", **fields)


WIDE_EVIDENCE = {eid: wide_row(i) for i, eid in enumerate(WIDE_IDS)}


def wide_sentence(i):
    return f"机构A预计2027年指标{i}为{i}.5%"


def wide_claim(i, cite=None):
    return dict(text=wide_sentence(i), evidence_ids=[WIDE_IDS[i if cite is None else cite]])


def wide_draft():
    """Block 0 states facts 0 and 1 citing the wrong evidence IDs; block 1 is a heading."""
    return {"blocks": [dict(kind="paragraph", claims=[wide_claim(0, cite=2), wide_claim(1, cite=2)]),
                       dict(kind="heading", level=3, text="小结")]}


def defect(missing, suggested=()):
    result = draft_mod.SynthesisDefect("重要证据未写入正文", missing=missing)
    result.suggested = list(suggested)
    return result


class Progress(jobs_mod.JobProgress):
    pass


class Repair:
    """targeted_repair under a scripted model that records every request."""

    def __init__(self, test, responses, *, missing=(0,), suggested=(), body=None, evidence=WIDE_EVIDENCE):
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
                self.repaired = repair_mod.targeted_repair(
                    generate, self.root, body or wide_draft(), defect([WIDE_IDS[i] for i in missing], [WIDE_IDS[i] for i in suggested]),
                    evidence, synthesis_fixture.TASK, section_title="测试", attempt=0)
                self.error = None
            except ValueError as exc:
                self.repaired, self.error = None, exc
            self.rejected = [common.load_record(path) for path in sorted((self.root / "rejected-repairs").glob("*.json"))]


class MissingOnlyRequest(unittest.TestCase):
    def test_request_carries_body_and_literal_locations(self):
        run = Repair(self, [{"patches": [dict(block=0, claim=0, text=wide_sentence(0), evidence_ids=[WIDE_IDS[2], WIDE_IDS[0]])]}])
        self.assertIsNone(run.error)
        payload = run.seen[0][1]
        self.assertEqual(payload["failing_blocks"], [])
        matched = payload["matched_blocks"]
        self.assertEqual([entry["index"] for entry in matched], [0])
        self.assertEqual(matched[0]["patchable_claims"], [0])
        self.assertEqual([claim["text"] for claim in matched[0]["claims"]], [wide_sentence(0), wide_sentence(1)])
        self.assertEqual(payload["missing_locations"], {WIDE_IDS[0]: [{"block": 0, "claim": 0}]})
        self.assertEqual([(row["index"], row["kind"]) for row in payload["body_outline"]],
                         [(0, "paragraph"), (1, "heading")])
        self.assertEqual(payload["missing_important_evidence"], {WIDE_IDS[0]: WIDE_EVIDENCE[WIDE_IDS[0]]["summary"]})

    def test_literal_match_patch_adds_the_citation_and_keeps_other_sentences(self):
        run = Repair(self, [{"patches": [dict(block=0, claim=0, text=wide_sentence(0), evidence_ids=[WIDE_IDS[2], WIDE_IDS[0]])]}])
        blocks = run.repaired["blocks"]
        self.assertEqual(blocks[0]["claims"][0]["evidence_ids"], [WIDE_IDS[2], WIDE_IDS[0]])
        self.assertEqual(blocks[0]["claims"][1], wide_draft()["blocks"][0]["claims"][1])
        self.assertEqual(blocks[1], wide_draft()["blocks"][1])

    def test_patch_of_an_unmatched_sentence_is_rejected(self):
        patch = {"patches": [dict(block=0, claim=1, text=wide_sentence(1), evidence_ids=[WIDE_IDS[1]])]}
        run = Repair(self, [patch, patch])
        self.assertIsInstance(run.error, ValueError)
        self.assertEqual(len(run.seen), 2)

    def test_matching_is_literal_not_numeric_substring(self):
        body = {"blocks": [dict(kind="paragraph", claims=[dict(text="机构A预计2027年指标0为10.5%", evidence_ids=[WIDE_IDS[2]])])]}
        run = Repair(self, [{"additions": [{"after": 0, "block": dict(kind="paragraph", claims=[wide_claim(0)])}]}], body=body)
        self.assertEqual(run.seen[0][1]["matched_blocks"], [])
        self.assertEqual(run.seen[0][1]["missing_locations"], {})
        self.assertEqual(len(run.repaired["blocks"]), 2)

    def test_other_institution_is_not_a_match(self):
        body = {"blocks": [dict(kind="paragraph", claims=[dict(text="机构B预计2027年指标0为0.5%", evidence_ids=[WIDE_IDS[2]])])]}
        run = Repair(self, [{"additions": [{"after": 0, "block": dict(kind="paragraph", claims=[wide_claim(0)])}]}], body=body)
        self.assertEqual(run.seen[0][1]["matched_blocks"], [])

    def test_additions_alone_are_a_valid_response(self):
        run = Repair(self, [{"additions": [{"after": 1, "block": dict(kind="paragraph", claims=[wide_claim(0)])}]}])
        self.assertEqual(len(run.repaired["blocks"]), 3)

    def test_empty_response_is_not_retried_and_is_counted_as_skipped(self):
        run = Repair(self, [{"patches": [], "replacements": [], "additions": []}, {"additions": []}])
        self.assertIsInstance(run.error, ValueError)
        self.assertEqual(len(run.seen), 1)
        self.assertEqual(run.progress.empty_repairs, 1)
        self.assertEqual(dict(run.progress.skipped_repairs), {"empty_response_not_retried": 1})
        self.assertEqual(len(run.rejected), 1)

    def test_large_missing_set_is_skipped_without_a_call(self):
        run = Repair(self, [], missing=range(synthesis_contracts_mod.SYNTHESIS_REPAIR_SKIP_MISSING))
        self.assertIsInstance(run.error, ValueError)
        self.assertEqual(run.seen, [])
        self.assertEqual(run.progress.calls, 0)
        self.assertEqual(dict(run.progress.skipped_repairs), {"large_missing_set": 1})

    def test_just_below_the_threshold_still_calls(self):
        run = Repair(self, [{"additions": [{"after": 1, "block": dict(kind="paragraph", claims=[wide_claim(0)])}]}],
                     missing=range(synthesis_contracts_mod.SYNTHESIS_REPAIR_SKIP_MISSING - 1))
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
                    repair_mod.targeted_repair(generate, Path(temp), wide_draft(), defect(WIDE_IDS[:synthesis_contracts_mod.SYNTHESIS_REPAIR_SKIP_MISSING]),
                                        WIDE_EVIDENCE, synthesis_fixture.TASK, section_title="测试", attempt=0)
        self.assertEqual(dict(progress.skipped_repairs), {"large_missing_set": 1})

    def test_suggested_evidence_is_optional_and_capped(self):
        run = Repair(self, [{"additions": [{"after": 1, "block": dict(kind="paragraph", claims=[wide_claim(0)])}]}],
                     missing=[0], suggested=range(3, 15))
        payload = run.seen[0][1]
        self.assertEqual(len(payload["suggested_evidence"]) + len(payload["missing_important_evidence"]),
                         synthesis_contracts_mod.SYNTHESIS_REPAIR_SUGGESTED_LIMIT)
        self.assertEqual(list(payload["missing_important_evidence"]), [WIDE_IDS[0]])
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
        body = {"blocks": [dict(kind="paragraph", claims=[wide_claim(0), wide_claim(1)])]}
        defect_ = draft_mod.SynthesisDefect("AI findings", blocks={0: ["同一事实重复"]})
        defect_.missing, defect_.suggested = [WIDE_IDS[2]], []
        seen = []
        responses = [{}, {"patches": [dict(block=0, claim=0, text=wide_sentence(0), evidence_ids=[WIDE_IDS[0]])],
                          "additions": [{"after": 0, "block": dict(kind="paragraph", claims=[wide_claim(2)])}]}]

        def generate(prompt, payload):
            seen.append(payload)
            return responses.pop(0)

        with TemporaryDirectory() as temp:
            repair_mod.targeted_repair(generate, Path(temp), body, defect_, WIDE_EVIDENCE, synthesis_fixture.TASK,
                                section_title="测试", attempt=0)
        feedback = seen[1]["validation_feedback"]
        self.assertIn(WIDE_IDS[2], feedback)
        self.assertIn(WIDE_EVIDENCE[WIDE_IDS[2]]["summary"], feedback)
        self.assertIn("additions", feedback)
        self.assertNotIn(") -", feedback)


class Importance(unittest.TestCase):
    def setUp(self):
        self.evidence = {eid: dict(row, relevance="direct", information_type="预测/估计数据") for eid, row in WIDE_EVIDENCE.items()}
        self.books = {"sources/a.txt": {"fields": {}}}

    def validate(self, body, *, importance, evidence=None, allow_open=False):
        evidence = evidence or self.evidence
        return draft_mod.validate_draft(dict(title="t", blocks=body, abstract=[], important_evidence=list(importance),
                                       omissions={}, limitations=[]),
                                  evidence, synthesis_fixture.TASK, self.books, section_title="测试",
                                  allow_open_omissions=allow_open)

    def explanation_evidence(self):
        evidence = {eid: dict(row, relevance="direct", information_type="预测/估计数据")
                    for eid, row in list(WIDE_EVIDENCE.items())[:2]}
        evidence[WIDE_IDS[2]] = dict(WIDE_EVIDENCE[WIDE_IDS[2]], information_type="分析解释", value_literal=None, value=None, unit=None)
        return evidence

    def test_self_reported_importance_is_not_a_hard_requirement(self):
        evidence = self.explanation_evidence()
        body = [dict(kind="paragraph", claims=[wide_claim(0), wide_claim(1)])]
        candidate, _, revision, importance, limitations = self.validate(
            body, importance=[WIDE_IDS[2]], evidence=evidence)
        self.assertEqual(candidate["dispositions"][WIDE_IDS[2]]["status"], "omitted")
        notice = [text for text in candidate["limitations"] if text.startswith("未纳入重要证据")]
        self.assertEqual(len(notice), 1)
        self.assertIn("模型自报", notice[0])

    def test_section_with_only_suggestions_discloses_all_omissions(self):
        evidence = {eid: dict(WIDE_EVIDENCE[eid], information_type="分析解释",
                              value_literal=None, value=None, unit=None)
                    for eid in WIDE_IDS[:3]}
        body = [dict(kind="paragraph", claims=[wide_claim(0)])]
        suggestions = WIDE_IDS[1:3]
        candidate, *_ = self.validate(body, importance=suggestions, evidence=evidence)
        notices = [text for text in candidate["limitations"] if "模型自报" in text]
        self.assertEqual(len(notices), len(suggestions))
        for eid in suggestions:
            disposition = candidate["dispositions"][eid]
            self.assertEqual(disposition["status"], "omitted")
            self.assertIn(document.omission_notice(evidence[eid], disposition["reason"], True), notices)

    def test_program_required_missing_still_raises_with_only_required_ids(self):
        evidence = self.explanation_evidence()
        body = [dict(kind="paragraph", claims=[wide_claim(0)])]
        with self.assertRaises(draft_mod.SynthesisDefect) as raised:
            self.validate(body, importance=[WIDE_IDS[2]], evidence=evidence)
        self.assertEqual(raised.exception.missing, [WIDE_IDS[1]])
        self.assertEqual(raised.exception.suggested, [WIDE_IDS[2]])

    def test_required_omission_disclosure_keeps_the_existing_wording(self):
        evidence = self.explanation_evidence()
        body = [dict(kind="paragraph", claims=[wide_claim(0)])]
        candidate, *_ = self.validate(body, importance=[], evidence=evidence, allow_open=True)
        reason = synthesis_contracts_mod.UNRESOLVED_OMISSION[True] + synthesis_contracts_mod.OMISSION_UNWRITTEN[True]
        self.assertIn(document.omission_notice(evidence[WIDE_IDS[1]], reason, True), candidate["limitations"])

    def test_audit_reports_required_and_suggested_separately(self):
        evidence = self.explanation_evidence()
        body = [dict(kind="paragraph", claims=[wide_claim(0), wide_claim(1)])]
        candidate, markdown, *_ = self.validate(body, importance=[WIDE_IDS[2]], evidence=evidence)
        stats = document.validate_candidate(
            candidate, document.parse_document(markdown, zh=True), evidence, synthesis_fixture.TASK,
            body_only=True, finalizing=True)
        self.assertEqual((stats["required_important_count"], stats["required_important_included_count"],
                          stats["required_inclusion_rate"]), (2, 2, 1.0))
        self.assertEqual((stats["suggested_important_count"], stats["suggested_important_included_count"],
                          stats["suggested_inclusion_rate"]), (1, 0, 0.0))
        self.assertEqual(stats["important_count"], 3)


class SkipAudit(unittest.TestCase):
    def test_progress_counts_skips_by_reason(self):
        progress = jobs_mod.JobProgress()
        progress.record_skipped_repair("large_missing_set")
        progress.record_skipped_repair("large_missing_set")
        progress.record_skipped_repair("empty_response_not_retried")
        self.assertEqual(dict(progress.skipped_repairs), {"large_missing_set": 2, "empty_response_not_retried": 1})

    def test_skips_are_reset_with_the_other_execution_counters(self):
        state = {"skipped_repairs": {"large_missing_set": 1}, "model_calls": 3, "phase": "x"}
        jobs_mod.reset_execution(state, "synthesis_queued", {})
        self.assertNotIn("skipped_repairs", state)


class FailingAndMissingRequest(unittest.TestCase):
    """Batch Q: failing sentences and missing items travel in one request that can place both."""

    def test_request_with_failing_sentences_also_carries_the_outline_and_one_response_fixes_both(self):
        seen = []
        responses = [{"patches": [dict(block=0, claim=0, text=wide_sentence(0), evidence_ids=[WIDE_IDS[0]]),
                                  dict(block=0, claim=1, text=wide_sentence(1), evidence_ids=[WIDE_IDS[1]])],
                      "additions": [{"after": 1, "block": dict(kind="paragraph", claims=[wide_claim(3)])}]}]

        def generate(prompt, payload):
            seen.append((prompt, payload))
            return responses.pop(0)

        failure = draft_mod.SynthesisDefect("x", blocks={0: ["S001: unsupported numbers in cited sentence: 0.5"]},
                                      missing=[WIDE_IDS[3]])
        with TemporaryDirectory() as temp:
            repaired = repair_mod.targeted_repair(generate, Path(temp), wide_draft(), failure, WIDE_EVIDENCE,
                                           synthesis_fixture.TASK, section_title="测试", attempt=0)
        self.assertEqual(len(seen), 1)
        prompt, payload = seen[0]
        self.assertEqual(payload["failing_blocks"][0]["index"], 0)
        self.assertEqual([(row["index"], row["kind"]) for row in payload["body_outline"]],
                         [(0, "paragraph"), (1, "heading")])
        self.assertEqual(list(payload["missing_important_evidence"]), [WIDE_IDS[3]])
        self.assertIn("also write every missing_important_evidence item in this same response as additions", prompt)
        self.assertEqual(len(repaired["blocks"]), 3)
        self.assertEqual(repaired["blocks"][0]["claims"][0]["evidence_ids"], [WIDE_IDS[0]])


class RepeatedFailedPatch(unittest.TestCase):
    """Batch Q: a sentence that still fails after a patch is not patched again with the same text and citations."""

    def failure(self):
        rows = [dict(claim=i, statement=wide_sentence(i), evidence_ids=[WIDE_IDS[2]]) for i in (0, 1)]
        return draft_mod.SynthesisDefect("x", blocks={0: ["S001: unsupported numbers in cited sentence: 0.5"]},
                                   sentences={0: rows})

    def test_support_covers_the_numbers_of_every_failing_sentence(self):
        message = ("S002: unsupported numbers in cited sentence: 91, 2027; "
                   "S008: unsupported numbers in cited sentence: 5, 6")
        evidence = {WIDE_IDS[0]: dict(WIDE_EVIDENCE[WIDE_IDS[0]], quote="其中2027年为91。"),
                    WIDE_IDS[1]: dict(WIDE_EVIDENCE[WIDE_IDS[1]], quote="贡献约5个百分点，另一项超过6个百分点。")}
        self.assertEqual(sorted(repair_mod.repair_support(evidence, [message], set())), sorted(evidence))

    def test_repeat_is_rejected_marked_and_the_changed_patch_is_accepted(self):
        same = dict(block=0, claim=0, text=wide_sentence(0), evidence_ids=[WIDE_IDS[2]])
        tried = {repair_mod.patch_key(same)}
        seen = []
        responses = [{"patches": [same, dict(block=0, claim=1, text=wide_sentence(1), evidence_ids=[WIDE_IDS[1]])]},
                     {"patches": [dict(same, evidence_ids=[WIDE_IDS[0]]),
                                  dict(block=0, claim=1, text=wide_sentence(1), evidence_ids=[WIDE_IDS[1]])]}]

        def generate(prompt, payload):
            seen.append(payload)
            return responses.pop(0)

        with TemporaryDirectory() as temp:
            repaired = repair_mod.targeted_repair(generate, Path(temp), wide_draft(), self.failure(), WIDE_EVIDENCE,
                                           synthesis_fixture.TASK, section_title="测试", attempt=1, tried=tried)
        self.assertEqual(len(seen), 2)
        marked = [row.get("previous_patch_failed") for row in seen[0]["failing_blocks"][0]["failing_sentences"]]
        self.assertEqual(marked, [True, None])
        self.assertIn("repeats a sentence", seen[1]["validation_feedback"])
        self.assertEqual(repaired["blocks"][0]["claims"][0]["evidence_ids"], [WIDE_IDS[0]])
        self.assertIn(repair_mod.patch_key(dict(block=0, claim=1, text=wide_sentence(1), evidence_ids=[WIDE_IDS[1]])), tried)

    def test_exhausted_forced_repair_calls_the_model_again_when_resumed(self):
        calls = []

        def generate(prompt, payload):
            calls.append(payload)
            return {}

        with TemporaryDirectory() as temp:
            for advisory in (False, True):
                calls.clear()
                root = Path(temp) / str(advisory)
                for _ in range(2):
                    with self.assertRaises(ValueError):
                        repair_mod.targeted_repair(generate, root, wide_draft(), self.failure(), WIDE_EVIDENCE,
                                            synthesis_fixture.TASK, section_title="测试", attempt=1,
                                            advisory=advisory)
                # A forced repair is requested again on every resume; only a disclosed advisory one replays.
                self.assertEqual(len(calls), 2 if advisory else 4)

    def test_one_unit_shares_the_tried_patches_across_its_attempts(self):
        from unittest.mock import patch
        sets = []

        def repair(generate, checkpoint, current, exc, evidence, task, *, section_title, attempt, tried):
            sets.append(tried)
            return current

        failure = self.failure()
        with patch.object(draft_mod, "stored_draft", return_value=wide_draft()),                 patch.object(draft_mod, "validate_draft", side_effect=failure),                 patch.object(repair_mod, "targeted_repair", side_effect=repair):
            with self.assertRaises(draft_mod.SynthesisDefect):
                draft_mod.build_unit(None, Path("."), synthesis_fixture.TASK, WIDE_EVIDENCE, {}, "", {}, section_title="测试")
        self.assertEqual(len(sets), synthesis_contracts_mod.SYNTHESIS_MAX_REPAIRS)
        self.assertTrue(all(item is sets[0] for item in sets))

    def test_table_patches_with_different_cells_are_different_patches(self):
        first = dict(block=0, claim=0, cells=["机构A", "1.5%"], evidence_ids=[WIDE_IDS[1]])
        self.assertNotEqual(repair_mod.patch_key(first), repair_mod.patch_key(dict(first, cells=["机构A", "2.5%"])))
        self.assertEqual(repair_mod.patch_key(first), repair_mod.patch_key(dict(first)))

    def test_changed_table_row_with_the_same_evidence_is_not_a_repeat(self):
        table = {"blocks": [dict(kind="table", headers=["机构", "预测"],
                                 rows=[dict(cells=["机构A", "0.5%"], evidence_ids=[WIDE_IDS[2]])])]}
        failed = dict(block=0, claim=0, cells=["机构A", "0.5%"], evidence_ids=[WIDE_IDS[2]])
        tried = {repair_mod.patch_key(failed)}
        rows = [dict(claim=0, statement="机构A 0.5%", evidence_ids=[WIDE_IDS[2]])]
        failure = draft_mod.SynthesisDefect("x", blocks={0: ["S001: unsupported numbers in cited sentence: 0.5"]},
                                      sentences={0: rows})
        seen = []

        def generate(prompt, payload):
            seen.append(payload)
            return {"patches": [dict(failed, cells=["机构A", "预测值未列示"])]}

        with TemporaryDirectory() as temp:
            repaired = repair_mod.targeted_repair(generate, Path(temp), table, failure, WIDE_EVIDENCE,
                                           synthesis_fixture.TASK, section_title="测试", attempt=1, tried=tried)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0]["failing_blocks"][0]["failing_sentences"][0]["previous_patch_failed"])
        self.assertEqual(repaired["blocks"][0]["rows"][0]["cells"], ["机构A", "预测值未列示"])


def issue(**location):
    return dict(severity="major", target="一句", problem="归因不明", evidence="来源", suggestion="改写", type='other', **location)


class ReviewPatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        folder = synthesis_fixture.project(Path(self.temp.name) / "project")
        synthesis_fixture.retrieval(folder, "r")
        _, self.evidence = document.upstream(folder, "r")
        candidate, markdown = synthesis_fixture.candidate(self.evidence)
        self.draft = synthesis_fixture.model_draft(candidate, markdown)
        books = {row["source"]: {"fields": {}} for row in self.evidence.values()}
        self.patch = patch_mod.ReviewPatch(self.evidence, books, True)
        self.first = self.draft["blocks"][0]["claims"][0]
        self.second = self.draft["blocks"][1]["claims"][0]

    def test_table_note_is_located_and_patched_without_touching_rows(self):
        table = dict(kind='table', headers=['项目', '数值'],
                     rows=[dict(cells=['甲', '1'], evidence_ids=[IDS[0]])], note='原表注')
        draft = {'blocks': [table]}
        finding = issue(block=0, claim=None)
        self.assertIsNone(self.patch.location_error(draft, finding))
        focus = self.patch.focus(draft, {'A1': finding})
        self.assertEqual(focus['blocks'][0]['block_note'], '原表注')
        result = self.patch.apply(draft, {'note_patches': [{'block': 0, 'note': '核实后的表注'}]},
                                  {'A1': finding})
        self.assertEqual(result['blocks'][0]['note'], '核实后的表注')
        self.assertEqual(result['blocks'][0]['rows'], table['rows'])
        result = self.patch.apply(draft, {'note_patches': [{'block': 0, 'note': '有来源的表注',
                                                          'evidence_ids': [next(iter(self.evidence))]}]},
                                  {'A1': finding})
        self.assertEqual(result['blocks'][0]['note_evidence_ids'], [next(iter(self.evidence))])
        with self.assertRaisesRegex(ValueError, 'note evidence must be citable'):
            self.patch.apply(draft, {'note_patches': [{'block': 0, 'note': '无权限的表注',
                                                       'evidence_ids': ['E' + '0' * 24]}]}, {'A1': finding})
        with self.assertRaises(ValueError):
            self.patch.apply(draft, {'note_patches': [{'block': 0, 'note': '其他'}]},
                             {'A1': issue(block=0, claim=0)})

    def test_table_note_finding_passes_review_patch_and_verification(self):
        eid = next(iter(self.evidence))
        table = dict(kind='table', headers=['内容'], rows=[dict(cells=['甲'], evidence_ids=[eid])], note='旧附注')
        self.draft['blocks'] = [table]
        log = []
        response = {'note_patches': [{'block': 0, 'note': '有证据的附注', 'evidence_ids': [eid]}]}
        result = self.run_review(self.model(verdicts=[response], found=[issue(block=0, claim=None)], log=log))
        self.assertEqual(result['blocks'][0]['note_evidence_ids'], [eid])
        self.assertEqual(result['blocks'][0]['rows'], table['rows'])
        verification = next(data for prompt, data in log if prompt.startswith('COLLABORATION targeted'))
        self.assertEqual(verification['focus']['blocks'][0]['block_note_evidence_ids'], [eid])

    def test_focus_keeps_same_source_original_context_for_verification(self):
        own = dict(EVIDENCE[IDS[0]], relevance='direct', value=1)
        context = dict(EVIDENCE[IDS[1]], relevance='necessary_context', quote='年报通用说明')
        unrelated = dict(EVIDENCE[IDS[2]], source='sources/other.txt', relevance='necessary_context')
        reviewer = patch_mod.ReviewPatch({IDS[0]: own, IDS[1]: context}, BOOKS, True,
                                         section_evidence={0: {IDS[0], IDS[1]}},
                                         necessary={IDS[1]: context, IDS[2]: unrelated})
        draft = {'sections': [{'index': 0, 'blocks': [paragraph(claim(0))]}]}
        focus = reviewer.focus(draft, {'A1': issue(section=0, block=0, claim=0)})
        self.assertEqual(focus['necessary_source_evidence'][IDS[1]]['quote'], '年报通用说明')
        self.assertEqual(focus['necessary_source_evidence'][IDS[1]]['location'], context['location'])
        self.assertNotIn(IDS[2], focus['necessary_source_evidence'])
        self.assertIn(IDS[1], focus['blocks'][0]['citable_evidence_ids'])

    def test_cross_section_dispositions_merge_only_for_explicit_borrowing(self):
        record = lambda status: {'status': status, 'important': False,
                                  **({'reason': '未引用'} if status == 'omitted' else {})}
        def section(dispositions, borrowed=()):
            return {'candidate': {'dispositions': dispositions, 'paragraphs': []},
                    'draft': {'title': '章节', 'blocks': [], 'important_evidence': [],
                              'omissions': {}, 'limitations': []}, 'borrowed_evidence': borrowed}
        evidence = {IDS[0]: EVIDENCE[IDS[0]], IDS[1]: dict(EVIDENCE[IDS[1]], relevance='necessary_context')}
        outline = {'title': '报告', 'sections': [{'title': '一'}, {'title': '二'}]}
        sections = [section({IDS[1]: record('omitted')}),
                    section({IDS[0]: record('included'), IDS[1]: record('included')}, [IDS[1]])]
        _, merged, _, _ = plan_mod.assemble_sections(outline, sections, evidence)
        self.assertEqual(merged[IDS[1]]['status'], 'included')
        sections[1]['borrowed_evidence'] = []
        with self.assertRaisesRegex(ValueError, '分节证据重复'):
            plan_mod.assemble_sections(outline, sections, evidence)
        sections[1]['borrowed_evidence'] = [IDS[1]]
        evidence[IDS[1]]['relevance'] = 'indirect'
        with self.assertRaisesRegex(ValueError, '借用证据不属于'):
            plan_mod.assemble_sections(outline, sections, evidence)

    def test_borrowed_table_note_must_match_the_table_source(self):
        own_a = dict(EVIDENCE[IDS[0]], source='a')
        own_b = dict(EVIDENCE[IDS[1]], source='b')
        context_a = dict(EVIDENCE[IDS[2]], source='a', relevance='necessary_context')
        context_b = dict(EVIDENCE[IDS[3]], source='b', relevance='necessary_context')
        evidence = dict(zip(IDS, [own_a, own_b, context_a, context_b]))
        reviewer = patch_mod.ReviewPatch(evidence, {}, True, section_evidence={0: set(IDS)},
                                         owned_evidence={0: {IDS[0], IDS[1]}})
        table = dict(kind='table', headers=['项目'], rows=[dict(cells=['甲'], evidence_ids=[IDS[0]])], note='注')
        draft = {'sections': [{'index': 0, 'blocks': [table]}]}
        finding = {'A1': issue(section=0, block=0, claim=None)}
        response = lambda eid: {'note_patches': [{'section': 0, 'block': 0, 'note': '注', 'evidence_ids': [eid]}]}
        self.assertEqual(reviewer.apply(draft, response(IDS[2]), finding)['sections'][0]['blocks'][0]
                         ['note_evidence_ids'], [IDS[2]])
        with self.assertRaisesRegex(ValueError, 'match a cited table source'):
            reviewer.apply(draft, response(IDS[3]), finding)

    def test_invalid_cited_table_note_is_located_and_withheld_alone(self):
        eid = next(iter(self.evidence))
        table = dict(kind='table', headers=['内容'],
                     rows=[dict(cells=[self.evidence[eid]['quote']], evidence_ids=[eid])],
                     note='未经证据支持的99.9%', note_evidence_ids=[eid])
        draft = dict(self.draft, blocks=[table])
        with self.assertRaises(draft_mod.SynthesisDefect) as caught:
            draft_mod.validate_draft(draft, self.evidence, synthesis_fixture.TASK, self.patch.books,
                                     section_title='章节')
        self.assertEqual(caught.exception.sentences[0], [dict(claim=None)])
        reduced, notices = draft_mod.withhold_invalid(draft, self.evidence, synthesis_fixture.TASK, '章节')
        self.assertEqual(reduced['blocks'][0]['rows'], table['rows'])
        self.assertNotIn('note', reduced['blocks'][0])
        self.assertNotIn('note_evidence_ids', reduced['blocks'][0])
        self.assertEqual(len(notices), 1)

    def model(self, *, verdicts, found=None, log=None):
        """Scripted review, adjudication (the next response of verdicts) and verification."""
        queue = list(verdicts)
        found = [issue(block=0, claim=0)] if found is None else found

        def generate(prompt, data):
            if log is not None:
                log.append((prompt, deepcopy(data)))
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": found}
            if prompt.startswith("COLLABORATION main"):
                return queue.pop(0)
            if prompt.startswith("COLLABORATION targeted"):
                return {"checks": {key: {"status": "resolved", "reason": "已核对"} for key in data["issues"]},
                        "regressions": []}
            raise AssertionError(prompt)
        return generate

    def good(self, text=None):
        return {"patches": [dict(block=0, claim=0, text=text or self.first["text"],
                                 evidence_ids=self.first["evidence_ids"])]}

    def run_review(self, generate, audit=None):
        return c.run(generate, "synthesize", {"evidence": self.evidence}, stage="synthesis", audit=audit,
                     initial=deepcopy(self.draft), patch=self.patch,
                     expected={"title": "str", "blocks": "list", "abstract": "list"},
                     invalid_output=host.InvalidModelOutput)

    def test_adjudication_and_verification_see_only_the_located_block(self):
        log = []
        result = self.run_review(self.model(verdicts=[self.good("改写后的句子。")], log=log))
        self.assertEqual(result["blocks"][0]["claims"][0]["text"], "改写后的句子。")
        self.assertEqual(result["blocks"][1], self.draft["blocks"][1])
        main = next(data for prompt, data in log if prompt.startswith("COLLABORATION main"))
        self.assertNotIn("draft", main)
        self.assertNotIn("input", main)
        self.assertEqual([row["block"] for row in main["focus"]["blocks"]], [0])
        self.assertEqual(set(main["focus"]["evidence"]), draft_mod.block_evidence(self.draft["blocks"][0]))
        # The reviewer still reads the whole draft with all its evidence.
        review = next(data for prompt, data in log if prompt.startswith("COLLABORATION independent"))
        self.assertEqual(len(review["draft"]["blocks"]), 2)
        verify = next(data for prompt, data in log if prompt.startswith("COLLABORATION targeted"))
        self.assertNotIn("draft", verify)
        self.assertEqual(verify["focus"]["blocks"][0]["claims"][0]["text"], "改写后的句子。")

    def test_minor_source_fidelity_finding_is_patched_and_verified(self):
        finding = dict(issue(block=0, claim=0), severity="minor",
                       problem="把编制时区分两类数据写成了表格展示方式")
        log, audit = [], {}
        result = self.run_review(self.model(verdicts=[self.good("编制方区分两类数据。")],
                                            found=[finding], log=log), audit)
        self.assertEqual(result["blocks"][0]["claims"][0]["text"], "编制方区分两类数据。")
        main = next(data for prompt, data in log if prompt.startswith("COLLABORATION main"))
        self.assertEqual(main["issues"]["A1"]["severity"], "minor")
        self.assertTrue(any(prompt.startswith("COLLABORATION targeted") for prompt, _ in log))
        self.assertFalse(audit.get("open_issues"))

    def test_unrepaired_minor_source_fidelity_finding_is_disclosed(self):
        finding = dict(issue(block=0, claim=0), severity="minor",
                       problem="把编制时区分两类数据写成了表格展示方式")
        audit = {}
        self.run_review(self.model(verdicts=[{"patches": []}] * 3, found=[finding]), audit)
        self.assertIn("表格展示方式", c.open_notes(audit)[0])

    def test_repetition_found_after_a_revision_records_that_revision_without_another_patch(self):
        audit = {}
        calls = []
        def generate(prompt, data):
            calls.append(prompt)
            if prompt.startswith('COLLABORATION independent'):
                return {'issues': [issue(block=0, claim=0)]}
            if prompt.startswith('COLLABORATION main'):
                return self.good('已修正的句子。')
            if prompt.startswith('COLLABORATION targeted'):
                return {'checks': {key: {'status': 'resolved', 'reason': '已核对'} for key in data['issues']},
                        'regressions': [dict(issue(block=0, claim=0), type='repeated_fact',
                                             other={'section': None, 'block': 1, 'claim': 0})]}
            raise AssertionError(prompt)
        result = self.run_review(generate, audit=audit)
        self.assertEqual(result['blocks'][0]['claims'][0]['text'], '已修正的句子。')
        self.assertEqual(sum(p.startswith('COLLABORATION main') for p in calls), 1)
        name, = audit['duplicate_issues']
        self.assertEqual(audit['duplicate_drafts'][name]['blocks'][0]['claims'][0]['text'], '已修正的句子。')

    def test_patch_naming_an_unlisted_sentence_is_rejected_with_a_concrete_reason(self):
        log = []
        wrong = {"patches": [dict(block=1, claim=0, text="别处。", evidence_ids=self.second["evidence_ids"])]}
        result = self.run_review(self.model(verdicts=[wrong, self.good("改写后的句子。")], log=log))
        self.assertEqual(result["blocks"][1], self.draft["blocks"][1])
        mains = [data for prompt, data in log if prompt.startswith("COLLABORATION main")]
        self.assertEqual(len(mains), 2)
        self.assertIn("one of section:block:claim -:0:0", mains[1]["validation_feedback"])

    def test_patched_sentence_must_pass_the_program_check(self):
        log = []
        bad = {"patches": [dict(block=0, claim=0, text="改写。", evidence_ids=["E" + "0" * 24])]}  # not supplied
        self.run_review(self.model(verdicts=[bad, self.good("改写后的句子。")], log=log))
        mains = [data for prompt, data in log if prompt.startswith("COLLABORATION main")]
        self.assertIn("rejected by the program check", mains[1]["validation_feedback"])

    def test_patched_sentence_with_a_number_its_evidence_lacks_is_rejected(self):
        log = []
        result = self.run_review(self.model(
            verdicts=[self.good("该指标增长99.9%。"), self.good("改写后的句子。")], log=log))
        mains = [data for prompt, data in log if prompt.startswith("COLLABORATION main")]
        self.assertIn("unsupported numbers in cited sentence: 99.9", mains[1]["validation_feedback"])
        self.assertEqual(result["blocks"][0]["claims"][0]["text"], "改写后的句子。")

    def test_identical_rejection_is_not_retried_and_the_finding_is_disclosed(self):
        log, audit = [], {}
        result = self.run_review(self.model(verdicts=[{"patches": []}] * 3, log=log), audit)
        self.assertEqual(result, self.draft)
        mains = [(prompt, data) for prompt, data in log if prompt.startswith("COLLABORATION main")]
        self.assertEqual(len(mains), 2)  # the second call carries new feedback; a third would repeat it
        self.assertNotEqual(mains[0], mains[1])
        self.assertEqual(list(audit["open_issues"]), ["A1"])
        self.assertEqual(c.open_notes(audit), [c.OPEN_PREFIX + "一句：归因不明"])

    def test_terminal_refusal_is_replayed_on_resume(self):
        checkpoint = Path(self.temp.name) / "collaboration"
        kwargs = dict(stage="synthesis", initial=deepcopy(self.draft), patch=self.patch, checkpoint=checkpoint,
                      expected={"title": "str", "blocks": "list", "abstract": "list"},
                      invalid_output=host.InvalidModelOutput)
        first = c.run(self.model(verdicts=[{"patches": []}] * 3), "synthesize", {"evidence": self.evidence}, **kwargs)
        log = []
        # A valid patch offered on resume must not replace the stored outcome or break the receipt.
        again = c.run(self.model(verdicts=[self.good("改写后的句子。")], log=log), "synthesize",
                      {"evidence": self.evidence}, **kwargs)
        self.assertEqual(again, first)
        self.assertFalse(any(prompt.startswith("COLLABORATION main") for prompt, _ in log))

    def test_repeated_rejection_on_the_same_checkpoint_does_not_crash(self):
        checkpoint = Path(self.temp.name) / "collaboration"
        for _ in range(2):  # a failed step is not stored, so the second run asks and is rejected again
            with self.assertRaises(c.ReviewFormatError):
                c.run(lambda prompt, data: {"issues": "bad"}, "synthesize", {"evidence": self.evidence},
                      stage="synthesis", initial=deepcopy(self.draft), patch=self.patch, checkpoint=checkpoint,
                      expected={"title": "str", "blocks": "list", "abstract": "list"},
                      invalid_output=host.InvalidModelOutput)

    def test_unlocated_finding_retries_once_then_is_disclosed_without_adjudication(self):
        log, audit = [], {}
        result = self.run_review(self.model(verdicts=[], found=[issue()], log=log), audit)
        self.assertEqual(result, self.draft)
        self.assertFalse(any(prompt.startswith("COLLABORATION main") for prompt, _ in log))
        self.assertEqual(list(audit["open_issues"]), ["A1"])
        self.assertEqual(len(log), 2)
        self.assertIn("invalid section/block/claim", log[1][1]["validation_feedback"])

    def test_location_retry_cannot_drop_the_first_reviews_finding(self):
        requests = []
        def model(prompt, data):
            self.assertTrue(prompt.startswith("COLLABORATION independent"))
            requests.append(data)
            return {"issues": [issue()]} if len(requests) == 1 else {"issues": []}

        audit = {}
        self.assertEqual(self.run_review(model, audit), self.draft)
        self.assertEqual(requests[1]["previous_issues"], [issue()])
        self.assertEqual(list(audit["open_issues"]), ["A1"])

    def test_invalid_section_ordinal_is_retried_with_supplied_indices(self):
        sections = {"sections": [{"index": 6, "blocks": self.draft["blocks"]}]}
        self.patch = patch_mod.ReviewPatch(self.evidence, self.patch.books, True,
                                     section_evidence={6: set(self.evidence)})
        self.draft = sections
        reviews = []
        def model(prompt, data):
            if prompt.startswith("COLLABORATION independent"):
                reviews.append(data)
                return {"issues": [issue(section=0 if len(reviews) == 1 else 6, block=0, claim=0)]}
            if prompt.startswith("COLLABORATION main"):
                return {"patches": [dict(section=6, block=0, claim=0, text=self.first["text"],
                                         evidence_ids=self.first["evidence_ids"])]}
            return {"checks": {"A1": dict(status="resolved", reason="checked")}, "regressions": []}
        audit = {}
        c.run(model, "synthesize", {}, stage="synthesis", initial=sections, patch=self.patch,
              audit=audit, expected={"sections": "list"})
        self.assertEqual(len(reviews), 2)
        self.assertIn("'section': 6", reviews[1]["validation_feedback"])
        self.assertEqual(audit["decisions"], {"A1": "accept"})

    def test_a_table_row_is_focused_as_cells_without_a_joined_text(self):
        draft = {"blocks": [{"kind": "table", "headers": ["机构", "内容"],
                             "rows": [dict(cells=["机构A", "乙"], evidence_ids=[])]}]}
        (block,) = self.patch.focus(draft, {"A1": issue(block=0, claim=0)})["blocks"]
        self.assertEqual(block["claims"], [dict(claim=0, evidence_ids=[], cells=["机构A", "乙"],
                                                headers=["机构", "内容"])])

    def test_verification_sees_a_fix_made_only_in_the_sentence_note(self):
        log = []
        noted = self.good()
        noted["patches"][0]["note"] = "本稿仅部分回答研究问题。"
        self.run_review(self.model(verdicts=[noted], log=log))
        verify = next(data for prompt, data in log if prompt.startswith("COLLABORATION targeted"))
        self.assertEqual(verify["focus"]["blocks"][0]["claims"][0]["note"], "本稿仅部分回答研究问题。")

    def test_apply_replaces_only_named_sentences(self):
        revised = self.patch.apply(self.draft, self.good("改写后的句子。"), {"A1": issue(block=0, claim=0)})
        self.assertEqual(revised["blocks"][0]["claims"][1], self.draft["blocks"][0]["claims"][1])
        self.assertEqual(revised["blocks"][1], self.draft["blocks"][1])
        self.assertEqual(self.draft["blocks"][0]["claims"][0]["text"], self.first["text"])  # input untouched

    def test_a_neighbouring_sentence_of_the_located_block_may_be_patched(self):
        neighbour = self.draft["blocks"][0]["claims"][1]
        response = {"patches": [dict(block=0, claim=1, text="相邻句改写。", evidence_ids=neighbour["evidence_ids"])]}
        revised = self.patch.apply(self.draft, response, {"A1": issue(block=0, claim=0)})
        self.assertEqual(revised["blocks"][0]["claims"][0], self.first)
        self.assertEqual(revised["blocks"][0]["claims"][1]["text"], "相邻句改写。")
        self.assertEqual(self.patch.focus(self.draft, {"A1": issue(block=0, claim=0)})["blocks"][0]["issue_claims"], [0])

    def test_invalid_abstract_verdict_discloses_the_original_finding(self):
        audit = {}
        initial = {"abstract": [self.first]}
        def model(prompt, payload):
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": [issue()]}
            return {"incorrect_field": []}
        result = c.run(model, "synthesize", {}, stage="synthesis", initial=initial, audit=audit,
                       expected={"abstract": "list"})
        self.assertEqual(result, initial)
        self.assertEqual(list(audit["open_issues"]), ["A1"])

    def test_rejected_reply_is_kept_for_offline_diagnosis(self):
        from research_core.common import load_record
        wrong = {"patches": [dict(block=1, claim=0, text="别处。", evidence_ids=self.second["evidence_ids"])]}
        checkpoint = Path(self.temp.name) / "collaboration"
        c.run(self.model(verdicts=[wrong, self.good("改写后的句子。")]), "synthesize", {"evidence": self.evidence},
              stage="synthesis", initial=deepcopy(self.draft), patch=self.patch, checkpoint=checkpoint,
              expected={"title": "str", "blocks": "list", "abstract": "list"},
              invalid_output=host.InvalidModelOutput)
        record = load_record(next(checkpoint.glob("*/rejected/verdict-0.json")))
        self.assertEqual(record["response"], wrong)
        self.assertIn("one of section:block:claim", record["reason"])

    def test_location_fields_are_optional_and_malformed_ones_are_dropped(self):
        row = c._issues({"issues": [issue(block="0", claim=1, section=None)]})[0]
        self.assertNotIn("block", row)
        self.assertEqual(row["claim"], 1)
        self.assertNotIn("section", row)


class NoIdenticalRetryTests(unittest.TestCase):
    def test_same_rejection_feedback_is_not_sent_twice(self):
        prompts = []

        def generate(prompt, data):
            prompts.append((prompt, data.get("validation_feedback")))
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": []}
            return {"title": 1}  # always rejected for the same reason

        def reject(response):
            raise host.InvalidModelOutput("title must be text")
        with self.assertRaises(c.ReviewFormatError):
            c.run(generate, "produce", {"x": 1}, stage="synthesis", validate_result=reject,
                  invalid_output=host.InvalidModelOutput)
        self.assertEqual(len(prompts), 2)  # the first attempt and one retry with new feedback
        self.assertNotEqual(prompts[0], prompts[1])


if __name__ == "__main__":
    unittest.main()
