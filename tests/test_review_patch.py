"""Review adjudication by sentence patch, and no identical retries."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research_app import workflow as app
import test_synthesize as fixture

c = app.collaboration


def issue(**location):
    return dict(severity="major", target="一句", problem="归因不明", evidence="来源", suggestion="改写", **location)


class ReviewPatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        folder = fixture.project(Path(self.temp.name) / "project")
        fixture.retrieval(folder, "r")
        _, self.evidence = app.synthesize.upstream(folder, "r")
        candidate, markdown = fixture.candidate(self.evidence)
        self.draft = fixture.model_draft(candidate, markdown)
        books = {row["source"]: {"fields": {}} for row in self.evidence.values()}
        self.patch = app.ReviewPatch(self.evidence, books, True)
        self.first = self.draft["blocks"][0]["claims"][0]
        self.second = self.draft["blocks"][1]["claims"][0]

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
                     invalid_output=app.host.InvalidModelOutput)

    def test_adjudication_and_verification_see_only_the_located_block(self):
        log = []
        result = self.run_review(self.model(verdicts=[self.good("改写后的句子。")], log=log))
        self.assertEqual(result["blocks"][0]["claims"][0]["text"], "改写后的句子。")
        self.assertEqual(result["blocks"][1], self.draft["blocks"][1])
        main = next(data for prompt, data in log if prompt.startswith("COLLABORATION main"))
        self.assertNotIn("draft", main)
        self.assertNotIn("input", main)
        self.assertEqual([row["block"] for row in main["focus"]["blocks"]], [0])
        self.assertEqual(set(main["focus"]["evidence"]), app.block_evidence(self.draft["blocks"][0]))
        # The reviewer still reads the whole draft with all its evidence.
        review = next(data for prompt, data in log if prompt.startswith("COLLABORATION independent"))
        self.assertEqual(len(review["draft"]["blocks"]), 2)
        verify = next(data for prompt, data in log if prompt.startswith("COLLABORATION targeted"))
        self.assertNotIn("draft", verify)
        self.assertEqual(verify["focus"]["blocks"][0]["claims"][0]["text"], "改写后的句子。")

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
                      invalid_output=app.host.InvalidModelOutput)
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
                      invalid_output=app.host.InvalidModelOutput)

    def test_unlocated_finding_is_disclosed_without_adjudication(self):
        log, audit = [], {}
        result = self.run_review(self.model(verdicts=[], found=[issue()], log=log), audit)
        self.assertEqual(result, self.draft)
        self.assertFalse(any(prompt.startswith("COLLABORATION main") for prompt, _ in log))
        self.assertEqual(list(audit["open_issues"]), ["A1"])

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

    def test_rejected_reply_is_kept_for_offline_diagnosis(self):
        from common import load_record
        wrong = {"patches": [dict(block=1, claim=0, text="别处。", evidence_ids=self.second["evidence_ids"])]}
        checkpoint = Path(self.temp.name) / "collaboration"
        c.run(self.model(verdicts=[wrong, self.good("改写后的句子。")]), "synthesize", {"evidence": self.evidence},
              stage="synthesis", initial=deepcopy(self.draft), patch=self.patch, checkpoint=checkpoint,
              expected={"title": "str", "blocks": "list", "abstract": "list"},
              invalid_output=app.host.InvalidModelOutput)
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
            raise app.host.InvalidModelOutput("title must be text")
        with self.assertRaises(c.ReviewFormatError):
            c.run(generate, "produce", {"x": 1}, stage="synthesis", validate_result=reject,
                  invalid_output=app.host.InvalidModelOutput)
        self.assertEqual(len(prompts), 2)  # the first attempt and one retry with new feedback
        self.assertNotEqual(prompts[0], prompts[1])


if __name__ == "__main__":
    unittest.main()
