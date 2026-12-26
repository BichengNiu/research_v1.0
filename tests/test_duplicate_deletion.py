"""Deleting a sentence another sentence already states: mechanical checks and the two revision paths."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app import calls as calls_mod
from research_app.stages.synthesis import context as context_mod
from research_app.stages.synthesis import patch as patch_mod
from research_app.stages.synthesis import pipeline as pipeline_mod
from research_app.stages.synthesis import plan as plan_mod
import test_synthesize as synthesis_fixture


def eid(number):
    return f"E{number:024x}"


def claim(text, number=0):
    return dict(text=text, evidence_ids=[eid(number)])


def paragraph(*claims, **extra):
    return dict(kind="paragraph", claims=list(claims), **extra)


def table(headers, *rows, **extra):
    return dict(kind="table", headers=headers,
                rows=[dict(cells=list(cells), evidence_ids=[eid(number)]) for number, *cells in rows], **extra)


def heading(text, level=2):
    return dict(kind="heading", level=level, text=text)


def deletion(section, block, at, keep_section, keep_block, keep_at):
    return dict(section=section, block=block, claim=at, delete=True,
                keep=dict(section=keep_section, block=keep_block, claim=keep_at))


class DeleteDuplicatesTests(unittest.TestCase):
    def delete(self, drafts, *rows):
        originals = deepcopy(drafts)
        revised, refused, _ = patch_mod.delete_duplicates(drafts, list(rows))
        self.assertEqual(drafts, originals)
        return revised, refused

    def texts(self, draft):
        return [patch_mod.claim_sentence(group[position]) for block in draft["blocks"]
                for group, position in patch_mod.claim_slots(block) or ()]

    def test_a_repeated_sentence_is_deleted_and_the_kept_one_remembers_it(self):
        drafts = {0: dict(blocks=[paragraph(claim("机构A预计2026年增长6.5%。"))]),
                  1: dict(blocks=[paragraph(claim("机构A认为增产是动力。", 1), claim("2026年将增长6.5%。", 2))])}
        revised, refused = self.delete(drafts, deletion(1, 0, 1, 0, 0, 0))
        self.assertEqual(refused, {})
        self.assertEqual(self.texts(revised[1]), ["机构A认为增产是动力。"])
        self.assertEqual(revised[1]["duplicate_evidence"], [eid(2)])
        self.assertEqual(revised[0]["blocks"][0]["claims"][0]["covers"],
                         dict(evidence_ids=[eid(2)], numbers=["2026", "6.5"]))

    def test_a_number_missing_from_the_kept_sentence_keeps_the_original(self):
        drafts = {0: dict(blocks=[paragraph(claim("机构A预计增长6.5%。"))]),
                  1: dict(blocks=[paragraph(claim("2026年将增长6.5%。", 1))])}
        revised, refused = self.delete(drafts, deletion(1, 0, 0, 0, 0, 0))
        self.assertEqual(revised, drafts)
        self.assertIn("2026", refused[0])

    def test_a_decline_may_be_kept_with_its_sign(self):
        drafts = {0: dict(blocks=[table(["机构", "2026年"], (0, "机构A", "−4.7"))]),
                  1: dict(blocks=[paragraph(claim("2026年服务业收缩4.7%。", 1))])}
        _, refused = self.delete(drafts, deletion(1, 0, 0, 0, 0, 0))
        self.assertEqual(refused, {})
        drafts[1]["blocks"][0]["claims"][0]["text"] = "2026年服务业增长4.7%。"
        _, refused = self.delete(drafts, deletion(1, 0, 0, 0, 0, 0))
        self.assertIn("4.7", refused[0])

    def test_the_kept_sentence_must_exist_and_stay(self):
        drafts = {0: dict(blocks=[heading("甲"), paragraph(claim("相同判断。"), claim("相同判断。", 1))])}
        for row in (deletion(0, 1, 0, 0, 1, 0), deletion(0, 1, 0, 0, 1, 2), deletion(0, 1, 0, 0, 0, 0),
                    deletion(0, 1, 0, 3, 0, 0), deletion(0, 1, 0, 0, 1, None)):
            with self.subTest(keep=row["keep"]):
                revised, refused = self.delete(drafts, row)
                self.assertEqual(revised, drafts)
                self.assertEqual(list(refused), [0])
        revised, refused = self.delete(drafts, deletion(0, 1, 0, 0, 1, 1), deletion(0, 1, 1, 0, 1, 0))
        self.assertEqual(list(refused), [1])
        self.assertEqual(self.texts(revised[0]), ["相同判断。"])

    def test_a_table_row_needs_the_same_row_in_another_table(self):
        headers = ["机构", "2026年", "2027年"]
        drafts = {0: dict(blocks=[table(headers, (0, "机构A", "5.6", "7"), (1, "机构A", "5.6", "7")),
                                  paragraph(claim("机构A预计2026年5.6%、2027年7%。", 2))]),
                  1: dict(blocks=[table(headers, (3, "机构A", "5.6", "7")),
                                  table(headers, (4, "机构A", "7", "5.6"))])}
        for keep in ((0, 1, 0), (0, 0, 1), (1, 1, 0)):
            with self.subTest(keep=keep):
                revised, refused = self.delete(drafts, deletion(0, 0, 0, *keep))
                self.assertEqual(revised, drafts)
                self.assertEqual(list(refused), [0])
        revised, refused = self.delete(drafts, deletion(0, 0, 0, 1, 0, 0))
        self.assertEqual(refused, {})
        self.assertEqual(len(revised[0]["blocks"][0]["rows"]), 1)

    def test_text_may_repeat_a_table_row_or_a_table_note(self):
        drafts = {0: dict(blocks=[table(["机构", "2026年"], (0, "机构A", "6.7%"), note="各级财政口径应分别核对。"),
                                  paragraph(claim("机构A预测2026年为6.7%。", 1), claim("各级口径应分别核对。", 2),
                                            claim("另一判断。", 3))])}
        revised, refused = self.delete(drafts, deletion(0, 1, 0, 0, 0, 0), deletion(0, 1, 1, 0, 0, None))
        self.assertEqual(refused, {})
        self.assertEqual(self.texts(revised[0]), ["机构A 6.7%", "另一判断。"])
        self.assertEqual(revised[0]["blocks"][0]["covers"], dict(evidence_ids=[eid(2)], numbers=[]))

    def test_emptied_blocks_and_their_headings_are_removed(self):
        drafts = {0: dict(blocks=[paragraph(claim("保留判断。"))]),
                  1: dict(blocks=[heading("上级"),
                                  dict(kind="ul", items=[[claim("保留判断。", 1)], [claim("其他。", 2)]]),
                                  heading("下级", 3), paragraph(claim("保留判断。", 3)),
                                  heading("另一节"), heading("子节", 3), paragraph(claim("保留判断。", 4))])}
        revised, refused = self.delete(drafts, deletion(1, 1, 0, 0, 0, 0), deletion(1, 3, 0, 0, 0, 0),
                                       deletion(1, 6, 0, 0, 0, 0))
        self.assertEqual(refused, {})
        self.assertEqual(revised[1]["blocks"], [heading("上级"), dict(kind="ul", items=[[claim("其他。", 2)]])])
        self.assertEqual(revised[1]["duplicate_evidence"], [eid(1), eid(3), eid(4)])

    def test_the_record_follows_the_kept_sentence(self):
        drafts = {0: dict(blocks=[paragraph(claim("2026年增长6.5%。"), claim("2026年增长6.5%。", 1),
                                            claim("机构A称2026年增长6.5%。", 2))])}
        revised, refused = self.delete(drafts, deletion(0, 0, 0, 0, 0, 1), deletion(0, 0, 1, 0, 0, 2))
        self.assertEqual(refused, {})
        kept = revised[0]["blocks"][0]["claims"][0]
        self.assertEqual(kept["covers"]["evidence_ids"], [eid(0), eid(1)])
        rewrite = dict(block=0, claim=0, text="机构A称2026年增长。", evidence_ids=kept["evidence_ids"])
        with self.assertRaisesRegex(ValueError, "6.5"):
            patch_mod.apply_patches(revised[0], [rewrite], {0: {0}})
        rewrite["text"] = "机构A称2026年将增长6.5%。"
        patched = patch_mod.apply_patches(revised[0], [rewrite], {0: {0}})
        self.assertEqual(patched["blocks"][0]["claims"][0]["covers"], kept["covers"])


class RevisionDeletionTests(unittest.TestCase):
    FACT = "机构A预计2026年石油GDP增长6.5%。"
    OTHER = "机构A认为石油增产是增长动力。"

    def run_synthesis(self, *, repeated=FACT, review=False, audit=False):
        ids = [eid(number) for number in range(3)]
        texts = (self.FACT, repeated, self.OTHER)
        evidence = {key: dict(id=key, source="sources/a.txt", location=f"line {number}", quote=text, summary=text,
                              original_institution="机构A", value=None, information_type="分析解释")
                    for number, (key, text) in enumerate(zip(ids, texts))}
        evidence[ids[1]].update(relevance="direct", information_type="预测/估计数据")
        requests = []
        remove = dict(block=0, claim=0, delete=True, keep=dict(section=0, block=0, claim=0))

        def model(prompt, data):
            requests.append((prompt, data))
            if prompt.startswith("Plan one coherent"):
                return dict(title="研究材料", topics=["第一组判断", "第二组判断"])
            if prompt.startswith("Assign each supplied atom"):
                return {"assignments": {str(group["index"]): "T1" if group["atoms"][0]["index"] == 0 else "T2"
                                        for group in data["groups"]}}
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": [dict(severity="major", section=1, block=0, claim=0, target="第二组首句",
                                        problem="与第一组重复", evidence="同一预测", suggestion="删除")]
                        if review and "sections" in data["draft"] else []}
            if prompt.startswith("COLLABORATION main adjudication"):
                return {"patches": [dict(remove, section=1)]}
            if prompt.startswith("COLLABORATION targeted verification"):
                return {"checks": {"A1": {"status": "resolved", "reason": "已删除"}}, "regressions": []}
            if prompt.startswith("Audit reviewed sections"):
                return {"issues": [dict(sections=[1, 0], block=0, claim=0, type="repeated_fact",
                                        problem="第二组重复第一组的预测")] if audit else []}
            if prompt.startswith("Repair only the supplied failing blocks"):
                return {"patches": [remove]}
            if prompt.startswith("Check the supplied editable limitations"):
                return {"stale": {}}
            if prompt.startswith("Synthesize global abstract"):
                return {"abstract": [dict(text=self.OTHER, evidence_ids=[ids[2]])]}
            return {"blocks": [paragraph(*(dict(text=row["quote"], evidence_ids=[key])
                                           for key, row in data["evidence"].items()))]}

        outline = patch.object(plan_mod, "synthesis_outline", lambda *args: dict(title="研究材料", sections=[
            dict(title="第一组判断", items=[0]), dict(title="第二组判断", items=[1, 2])]))
        with TemporaryDirectory() as temp, outline:
            candidate, markdown = pipeline_mod.run(context_mod.SynthesisContext(
                task=synthesis_fixture.TASK, evidence=evidence, books={"sources/a.txt": {"fields": {}}},
                instructions="Synthesize all evidence",
                payload=dict(task=synthesis_fixture.TASK, scope="研究事项", evidence=evidence, feedback=[]),
                generate=calls_mod.bounded(model), root=Path(temp)))
        return candidate, markdown, ids, requests

    def assert_recorded_as_duplicate(self, candidate, markdown, ids):
        self.assertEqual(candidate["dispositions"][ids[1]], dict(
            status="omitted", important=True, reason="重复内容：与「第一组判断」（第1节第1段第1句）重复。"))
        self.assertEqual(markdown.count("6.5%"), 1)
        self.assertFalse(any(self.FACT in text for text in candidate["limitations"]), candidate["limitations"])

    def test_global_finding_deletes_a_sentence_kept_in_another_section(self):
        candidate, markdown, ids, requests = self.run_synthesis(audit=True)
        self.assert_recorded_as_duplicate(candidate, markdown, ids)
        self.assertFalse(any("与第一组的预测" in text or "重复第一组" in text for text in candidate["limitations"]))
        sent, = [data for prompt, data in requests if prompt.startswith("Repair only")]
        self.assertIn(dict(section=0, block=0, claim=0, text=self.FACT), sent["sentences"])

    def test_refused_deletion_keeps_the_original_and_discloses_it(self):
        candidate, markdown, ids, _ = self.run_synthesis(repeated="机构A预计2027年石油GDP增长7.2%。", audit=True)
        self.assertEqual(candidate["dispositions"][ids[1]]["status"], "included")
        self.assertIn("7.2%", markdown)
        self.assertTrue(any("保留原稿" in text and "7.2" in text for text in candidate["limitations"]))
        self.assertTrue(any("第二组重复第一组的预测" in text for text in candidate["limitations"]))

    def test_section_review_deletes_a_sentence_kept_in_another_section(self):
        candidate, markdown, ids, requests = self.run_synthesis(review=True)
        self.assert_recorded_as_duplicate(candidate, markdown, ids)
        sent, = [data for prompt, data in requests if prompt.startswith("COLLABORATION main")]
        self.assertIn(dict(section=0, block=0, claim=0, text=self.FACT), sent["focus"]["sentences"])


if __name__ == "__main__":
    unittest.main()
