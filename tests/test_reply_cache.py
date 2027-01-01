"""A refused model reply is asked again; an accepted one is reused. Uses the application's own generator."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from research_app import calls, host, jobs, projects
from research_app.stages.synthesis import collaboration, context, deduplicate, pipeline, repair, wire
from research_app.stages.synthesis import draft as draft_mod
from research_core import common
import test_synthesis_repair as fixtures
import test_synthesize as synthesis_fixture

STATE = dict(provider="deepseek", ai_settings=projects.resolve_ai_settings("deepseek", None),
             phase="synthesis_queued")
EID = fixtures.IDS[0]


def switched(state):
    """The state after the researcher continues with another model, as the application records it."""
    other = dict(state["ai_settings"], reasoning_effort="max")
    return dict(state, **projects.resume_settings(dict(state, retry=state["phase"]), state["provider"], other))


def application(root, transport, state=STATE):
    """The generator and saved-reply cache of one job run, as jobs.work_once builds them."""
    progress = jobs.JobProgress()
    progress.response_dir = Path(root) / "responses"
    progress.response_namespace = common.key(
        [state["provider"], state["ai_settings"], state.get("checkpoint_service") or {}])
    with patch.object(host, "model", lambda instructions, payload, **_: transport(instructions, payload)):
        return jobs.job_generator(state, "test-key", progress=progress)


class Transport:
    def __init__(self, *replies):
        self.replies, self.sent = list(replies), 0

    def __call__(self, instructions, payload):
        self.sent += 1
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def accept(response):
    if response != {"ok": 1}:
        raise ValueError("refused")
    return response


class SavedReplies(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def ask(self, transport, state=STATE, payload=None, attempts=1):
        generate = application(self.root, transport, state)
        return calls.checked_call(generate, "Synthesize all evidence", payload or {}, accept,
                                  attempts=attempts, error_prefix="")[1]

    def test_refused_reply_is_asked_again_and_the_accepted_one_reused(self):
        bad, good = Transport({"no": 1}), Transport({"ok": 1})
        with self.assertRaises(ValueError):
            self.ask(bad)
        self.assertEqual(self.ask(good), {"ok": 1})
        self.assertEqual(self.ask(Transport()), {"ok": 1})
        self.assertEqual((bad.sent, good.sent), (1, 1))

    def test_every_bounded_attempt_is_a_real_request(self):
        transport = Transport({"no": 1}, {"no": 1}, {"ok": 1})
        # The second and third attempt send the same request: its refused reply must not answer the third.
        self.assertEqual(self.ask(transport, attempts=3), {"ok": 1})
        self.assertEqual(transport.sent, 3)

    def test_unreadable_reply_is_not_replayed(self):
        payload = {"evidence": {EID: "text"}}
        with self.assertRaises(ValueError):
            self.ask(Transport({"evidence_ids": ["@E9"]}), payload=payload)
        self.assertEqual(self.ask(Transport({"ok": 1}), payload=payload), {"ok": 1})

    def test_quota_error_propagates_and_saves_nothing(self):
        with self.assertRaises(host.ModelQuotaError):
            self.ask(Transport(host.ModelQuotaError("quota")))
        self.assertEqual(list(self.root.rglob("*.json")), [])

    def test_reply_received_before_an_interruption_is_reused_until_the_model_changes(self):
        application(self.root, Transport({"ok": 1}))("Synthesize all evidence", {"validation_feedback": ""})
        self.assertEqual(self.ask(Transport()), {"ok": 1})
        other = Transport({"ok": 1})
        self.assertEqual(self.ask(other, switched(STATE)), {"ok": 1})
        self.assertEqual(other.sent, 1)

    def test_duplicate_judgement_missing_a_pair_or_malformed_is_asked_again(self):
        proof = {EID: dict(fixtures.EVIDENCE[EID], value="100", value_literal="100", unit="GWh", quote="100 GWh")}
        drafts = {0: {"blocks": [fixtures.paragraph(
            dict(text="Supply is 100 GWh.", evidence_ids=[EID]),
            dict(text="Supply increased to 100 GWh.", evidence_ids=[EID]))]}}
        complete = {"verdicts": [dict(pair=1, verdict="redundant")]}

        def judge(transport, state=STATE):
            ctx = context.SynthesisContext(task={}, evidence=proof, books={}, instructions="", payload={},
                                           generate=application(self.root, transport, state), root=self.root)
            return [row["verdict"] for row in deduplicate.deduplicate(ctx, drafts, {0: "S"}, {})]

        self.assertEqual(judge(Transport({"verdicts": []})), [None])
        self.assertEqual(judge(Transport({"bad": 1}, {"bad": 1}, {"bad": 1})), [None])
        self.assertEqual(judge(Transport(complete)), ["redundant"])
        self.assertEqual(judge(Transport()), ["redundant"])
        # The checkpoint namespace survives a switch of model, so an accepted judgement is not paid for again.
        self.assertEqual(judge(Transport(), switched(STATE)), ["redundant"])

    def test_refused_review_step_is_asked_again(self):
        def run(transport):
            return collaboration.run(application(self.root, transport), "Synthesize global abstract", {},
                                     stage="synthesis", checkpoint=self.root / "abstract-review",
                                     expected={"abstract": "list"})
        with self.assertRaises(collaboration.ReviewBlocked):
            run(Transport({}, {}, {}))
        transport = Transport({"abstract": []}, {"issues": []})
        self.assertEqual(run(transport), {"abstract": []})
        self.assertEqual(transport.sent, 2)

    def test_refused_repair_is_asked_again(self):
        draft = {"blocks": [fixtures.paragraph(fixtures.claim(0), fixtures.broken(1))]}
        defect = draft_mod.SynthesisDefect("block:0: x", blocks={0: ["block:0: x"]})

        def run(transport):
            return repair.targeted_repair(application(self.root, transport), self.root, draft, defect,
                                          fixtures.EVIDENCE, synthesis_fixture.TASK, section_title="S", attempt=0)
        with self.assertRaisesRegex(ValueError, "定向修复响应无效"):
            run(Transport({"x": 1}, {"x": 1}))
        transport = Transport({"x": 1}, {"x": 1})
        with self.assertRaisesRegex(ValueError, "定向修复响应无效"):
            run(transport)
        self.assertEqual(transport.sent, 2)

    def test_a_recorded_refusal_binds_only_the_model_that_produced_it(self):
        draft = {"blocks": [fixtures.paragraph(fixtures.claim(0), fixtures.broken(1))]}
        defect = draft_mod.SynthesisDefect("block:0: x", blocks={0: ["block:0: x"]})
        missing = draft_mod.SynthesisDefect("missing", missing=[fixtures.IDS[1]])
        abstract = [dict(text="机构A预计2027年增长7.7%", evidence_ids=[fixtures.IDS[1]])]

        def advisory(generate, root):
            return repair.targeted_repair(generate, root, draft, defect, fixtures.EVIDENCE, synthesis_fixture.TASK,
                                          section_title="S", attempt=0, advisory=True)

        def missing_only(generate, root):
            only = {"blocks": [fixtures.paragraph(fixtures.claim(0))]}
            return repair.targeted_repair(generate, root, only, missing, fixtures.EVIDENCE, synthesis_fixture.TASK,
                                          section_title="S", attempt=0)

        def abstract_patch(generate, root):
            return repair.repair_global_abstract(generate, root, abstract, fixtures.ABSTRACT_EVIDENCE,
                                                 set(fixtures.IDS), True, ())

        for name, call, reply, asks in (("advisory", advisory, {"x": 1}, 2), ("missing", missing_only, {"patches": []}, 1),
                                        ("abstract", abstract_patch, {}, 1)):
            with self.subTest(name), TemporaryDirectory() as temp:
                def run(state):
                    transport = Transport(*[reply] * 3)
                    try:
                        call(application(temp, transport, state), Path(temp))
                    except ValueError:
                        pass
                    return transport.sent
                self.assertEqual([run(STATE), run(STATE), run(switched(STATE)), run(switched(STATE))],
                                 [asks, 0, asks, 0])
                # A refusal saved before records named their model is replayed for any model, as it was then.
                for path in Path(temp).rglob("*.json"):
                    if path.parent.name in ("refused-repairs", "skipped-repairs"):
                        record = common.load_record(path)
                        record.pop("service")
                        common.save_record(path, record, overwrite=True)
                self.assertEqual(run(switched(STATE)), 0)

    def test_refused_isolated_review_is_asked_again_by_another_model(self):
        def run(transport, state=STATE):
            return collaboration.run(application(self.root, transport, state), "Review sections", {},
                                     stage="synthesis", checkpoint=self.root / "unit-review",
                                     initial={"sections": []}, patch=SimpleNamespace(
                                         rule="", locations=lambda draft: {}, location_error=lambda draft, row: None))
        with self.assertRaises(collaboration.ReviewBlocked):
            run(Transport({"x": 1}, {"x": 1}, {"x": 1}))
        with self.assertRaises(collaboration.ReviewBlocked):
            run(Transport())
        transport = Transport({"issues": []})
        self.assertEqual(run(transport, switched(STATE)), {"sections": []})
        self.assertEqual(transport.sent, 1)

    def test_a_disclosed_outcome_with_a_receipt_is_final_for_any_model(self):
        issue = dict(severity="major", target="t", problem="p", evidence="e", suggestion="s")

        def run(transport, state=STATE):
            audit = {}
            collaboration.run(application(self.root, transport, state), "Synthesize global abstract", {},
                              stage="synthesis", initial={"abstract": []}, checkpoint=self.root / "review",
                              expected={"abstract": "list"}, audit=audit)
            return sorted(audit.get("open_issues", {}))
        disclosed = run(Transport({"issues": [issue]}, {}, {}, {}))
        self.assertTrue(disclosed)
        self.assertEqual(run(Transport(), switched(STATE)), disclosed)


class InterruptedSynthesis(unittest.TestCase):
    """The whole pipeline: failed checks, then a quota stop, then the same model resumes."""

    def run_once(self, root, scripted, state=STATE):
        with patch.object(wire, "compact_synthesis_call", lambda i, p, *, generate: generate(i, p)):
            generate = application(root, scripted.model, state)
        return pipeline.run(context.SynthesisContext(
            task=synthesis_fixture.TASK, evidence=scripted.evidence, books={"sources/a.txt": {"fields": {}}},
            instructions="Synthesize all evidence",
            payload={"task": synthesis_fixture.TASK, "scope": "研究事项", "evidence": scripted.evidence,
                     "feedback": []},
            generate=generate, root=root / "large"))

    def test_resume_asks_only_the_failed_checks_again(self):
        bad_audit = lambda data: [dict(sections=[9], problem="x")]
        first = fixtures.Scripted(self, issues=bad_audit, stale=lambda data: {"99": "不存在"})
        model, checked = first.model, Event()

        def stops(prompt, data):
            if prompt.startswith("Synthesize global abstract"):
                # The quota error stops every other call, so let the concurrent limitation check finish first.
                self.assertTrue(checked.wait(30))
                raise host.ModelQuotaError("quota")
            reply = model(prompt, data)
            if first.calls["limitations"] == 3:
                checked.set()
            return reply
        first.model = stops
        second = fixtures.Scripted(self)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(host.ModelQuotaError):
                self.run_once(root, first)
            candidate, _ = self.run_once(root, second)
        self.assertEqual((first.calls["audit"], first.calls["limitations"]), (3, 3))
        self.assertEqual((second.calls["audit"], second.calls["limitations"]), (1, 1))
        self.assertEqual(second.calls["section"], 0)
        self.assertFalse(any("未通过格式校验" in text or "复核未完成" in text for text in candidate["limitations"]),
                         candidate["limitations"])

    def test_a_sealed_draft_is_delivered_even_when_a_check_never_saved_its_outcome(self):
        def finding(data):
            section, block = fixtures.Run.sentence_location(data, fixtures.IDS[1])
            return [dict(sections=[section], block=block, claim=0, type="forecast_versions",
                         evidence_ids=[fixtures.IDS[1]], problem="版本未说明")]
        repaired = lambda data: {"patches": [fixtures.patch_first_claim(
            data["failing_blocks"][0], "机构A关于研究事项 1 的来源陈述（已补充版本说明）。")]}
        for prefix, extra in (("Audit reviewed sections", {}),
                              ("Check the supplied editable limitations", {}),
                              ("Verify each global review finding", dict(issues=finding, repair=repaired))):
            with self.subTest(prefix), TemporaryDirectory() as temp:
                first, second = fixtures.Scripted(self, **extra), fixtures.Scripted(self)
                model, unreadable = first.model, []

                def broken(prompt, data):
                    if prompt.startswith(prefix):
                        unreadable.append(prompt)
                        raise host.InvalidModelOutput("unreadable JSON")
                    return model(prompt, data)
                first.model = broken
                sealed = self.run_once(Path(temp), first)
                self.assertTrue(unreadable)
                self.assertEqual(self.run_once(Path(temp), second), sealed)
                self.assertEqual(self.run_once(Path(temp), second, switched(STATE)), sealed)
                self.assertEqual(second.prompts, [])

    def test_a_damaged_sealed_checkpoint_stops_and_says_it_cannot_be_resumed(self):
        truncated = lambda path: path.write_bytes(b'{"payload":')
        emptied = lambda path: common.save_record(path, {}, overwrite=True)
        def sections_disown(path):
            # Without the receipt, and with a section that no longer matches, nothing can be verified.
            path.unlink()
            section = common.load_record(path.parent / "section-0.json")
            section["result"]["borrowed_evidence"] = ["E" + "0" * 24]
            common.save_record(path.parent / "section-0.json", section, overwrite=True)
        for name, damage in (("sealed.json", truncated), ("sealed.json", emptied), ("mapping.json", truncated),
                             ("section-0.json", truncated), ("mapping.json", sections_disown)):
            with self.subTest(name), TemporaryDirectory() as temp:
                self.run_once(Path(temp), fixtures.Scripted(self))
                damage(Path(temp) / "large" / name)
                second = fixtures.Scripted(self)
                with self.assertRaisesRegex(collaboration.CheckpointCorrupt, "封存断点") as caught:
                    self.run_once(Path(temp), second)
                self.assertEqual(second.prompts, [])
                state = dict(STATE)
                jobs.block_job(state, "synthesis_queued", caught.exception, "")
                self.assertEqual((state["error"], state["error_type"]), (str(caught.exception), "CheckpointCorrupt"))

    def test_an_interrupted_seal_is_completed_from_the_sealed_draft(self):
        write = common.atomic

        def full_disk(path, *args, **kwargs):
            if Path(path).name == "mapping.json":
                raise PermissionError("disk full")
            return write(path, *args, **kwargs)

        def unsaved_check(prompt_model):
            def model(prompt, data):
                if prompt.startswith("Check the supplied editable limitations"):
                    raise host.InvalidModelOutput("unreadable JSON")
                return prompt_model(prompt, data)
            return model
        with TemporaryDirectory() as temp:
            root, receipt_path = Path(temp), Path(temp) / "large" / "mapping.json"
            first = fixtures.Scripted(self)
            first.model = unsaved_check(first.model)
            with patch.object(common, "atomic", full_disk), self.assertRaises(PermissionError):
                self.run_once(root, first)
            second = fixtures.Scripted(self)
            sealed = self.run_once(root, second)
            self.assertEqual(second.prompts, [])
            receipt = common.load_record(receipt_path)
            receipt_path.unlink()
            self.assertEqual(self.run_once(root, second, switched(STATE)), sealed)
            self.assertEqual((second.prompts, common.load_record(receipt_path)), ([], receipt))
            # A new abstract protocol replaces the receipt; an interrupted replacement is completed too.
            with patch.object(collaboration, "SYNTHESIS_ABSTRACT_PROTOCOL", "changed-abstract-protocol"):
                with patch.object(common, "atomic", full_disk), self.assertRaises(PermissionError):
                    self.run_once(root, fixtures.Scripted(self))
                self.assertEqual(common.load_record(receipt_path), receipt)
                third = fixtures.Scripted(self)
                self.run_once(root, third)
                self.assertEqual(third.prompts, [])
                self.assertNotEqual(common.load_record(receipt_path), receipt)

    @staticmethod
    def finding(data):
        section, block = fixtures.Run.sentence_location(data, fixtures.IDS[1])
        return [dict(sections=[section], block=block, claim=0, type="forecast_versions",
                     evidence_ids=[fixtures.IDS[1]], problem="版本未说明")]

    @staticmethod
    def repaired(data):
        return {"patches": [fixtures.patch_first_claim(data["failing_blocks"][0],
                                                       "机构A关于研究事项 1 的来源陈述（已补充版本说明）。")]}

    def commit(self, root, unread=None, **extra):
        """One run whose prompts starting with ``unread`` give no readable reply."""
        scripted = fixtures.Scripted(self, **extra)
        model = scripted.model

        def broken(prompt, data):
            if unread and prompt.startswith(unread):
                raise host.InvalidModelOutput("unreadable JSON")
            return model(prompt, data)
        scripted.model = broken
        return self.run_once(root, scripted)

    @staticmethod
    def committed_files(root):
        return {path.name: path.read_bytes() for path in (root / "large").glob("section-*.json")}

    def test_a_new_abstract_protocol_redoes_only_the_closing_stage(self):
        # Whatever the sections were built on, answered or not, another model cannot change them any more.
        for name, extra, unread in (
                ("refused repair", dict(issues=self.finding, repair=lambda data: {"x": 1}), None),
                ("unread unit review", {}, "COLLABORATION independent review"),
                ("unread audit", {}, "Audit reviewed sections"),
                ("unread repair check", dict(issues=self.finding, repair=self.repaired), "Verify each global review")):
            with self.subTest(name), TemporaryDirectory() as temp:
                root = Path(temp)
                self.commit(root, unread, **extra)
                files = self.committed_files(root)
                with patch.object(collaboration, "SYNTHESIS_ABSTRACT_PROTOCOL", "changed-abstract-protocol"):
                    second = fixtures.Scripted(self, issues=self.finding, repair=self.repaired)
                    self.run_once(root, second, switched(STATE))
                self.assertEqual([second.calls[kind] for kind in ("section", "audit", "repair")], [0, 0, 0])
                self.assertEqual(self.committed_files(root), files)

    def test_a_draft_committed_without_its_sealed_copy_is_only_checked_offline(self):
        for name, unread, rebuilds in (("every step recorded", None, True),
                                       ("unread audit", "Audit reviewed sections", False),
                                       ("unread abstract review", "COLLABORATION independent review", False),
                                       ("unread limitation check", "Check the supplied editable limitations", False)):
            with self.subTest(name), TemporaryDirectory() as temp:
                root = Path(temp)
                draft = self.commit(root, unread)
                (root / "large" / "sealed.json").unlink()
                if name == "unread audit":
                    # As the previous version left it: a failed audit with no saved outcome.
                    (root / "large" / "global-issues.json").unlink(missing_ok=True)
                files = self.committed_files(root)
                second = fixtures.Scripted(self, issues=self.finding, repair=self.repaired)
                if rebuilds:
                    self.assertEqual(self.run_once(root, second, switched(STATE)), draft)
                else:
                    with self.assertRaises(collaboration.CheckpointCorrupt):
                        self.run_once(root, second, switched(STATE))
                self.assertEqual((second.prompts, self.committed_files(root)), ([], files))

    def test_a_committed_draft_without_its_sealed_copy_reads_saved_replies_and_sends_nothing(self):
        saved = lambda root: {path.name: path.read_bytes() for path in (root / "responses").iterdir()}
        for refused in ("COLLABORATION independent review", "Synthesize global abstract"):
            for case in ("marked", "unmarked", "no replies", "damaged", "switched"):
                with self.subTest((refused, case)), TemporaryDirectory() as temp:
                    root = Path(temp)
                    scripted = fixtures.Scripted(self)
                    model = scripted.model
                    scripted.model = lambda prompt, data: ({"x": 1} if prompt.startswith(refused)
                                                           else model(prompt, data))
                    draft = self.run_once(root, scripted)
                    (root / "large" / "sealed.json").unlink()
                    for path in (root / "responses").iterdir():
                        # The previous version kept refused replies unmarked.
                        if case == "no replies" or case == "unmarked" and path.suffix == ".refused":
                            path.unlink()
                        elif case == "damaged" and path.suffix == ".json":
                            path.write_text("{", encoding="utf-8")
                    files, replies = self.committed_files(root), saved(root)
                    second = fixtures.Scripted(self, issues=self.finding, repair=self.repaired)
                    if case in ("marked", "unmarked"):
                        self.assertEqual(self.run_once(root, second), draft)
                    else:
                        with self.assertRaises(collaboration.CheckpointCorrupt):
                            self.run_once(root, second, switched(STATE) if case == "switched" else STATE)
                    self.assertEqual((second.prompts, self.committed_files(root), saved(root)), ([], files, replies))

    def test_changed_inputs_never_overwrite_a_committed_draft(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            self.commit(root)
            files = self.committed_files(root)
            second = fixtures.Scripted(self)
            second.evidence = {key: dict(row, summary=row["summary"] + "改") for key, row in second.evidence.items()}
            with self.assertRaisesRegex(collaboration.CheckpointCorrupt, "输入"):
                self.run_once(root, second)
            self.assertEqual((second.prompts, self.committed_files(root)), ([], files))

    def test_resume_after_the_draft_is_sealed_rebuilds_the_same_draft_without_calls(self):
        first = fixtures.Scripted(self, issues=lambda data: [dict(sections=[0], problem="正文覆盖不足")],
                                  stale=lambda data: {"99": "不存在"})
        second = fixtures.Scripted(self)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            sealed = self.run_once(root, first)
            self.assertEqual(self.run_once(root, second), sealed)
        self.assertEqual(second.prompts, [])


if __name__ == "__main__":
    unittest.main()
