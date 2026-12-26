"""Regression tests for source-unit selection and durable checkpoints."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import hashlib

from research_app import host, jobs
from research_app.stages import selection
from research_app.stages.extraction import contracts
from research_core import selection as core
from selection_fixture import legacy_report


def atom(index, location, *, source="a", source_hash="hash", quote="text"):
    eid = f"E{index:024x}"
    return eid, dict(id=eid, source=source, source_hash=source_hash, location=location,
                     quote=quote, quote_start=0, summary=str(index), value=None)


class GroupSelection(TestCase):
    def test_model_view_retains_source_and_anchor_words_without_storage_ids(self):
        _, raw = atom(1, "table/1", quote="Output is 4")
        raw.update(report_label="Annual report", claim_id="C123", source_id="D123", chunk_id="CH1",
                   unit="tonnes", value="4", qualifier="about", publication_date="2026",
                   relation_anchors=[dict(chunk_id="CH2", quote_start=5, quote="Units: tonnes")])
        row, = selection.selection_input_rows([raw])
        shown, sources = selection.selection_batch_view([row, row])
        self.assertEqual(sources, {"S1": {"source": "a", "report_label": "Annual report"}})
        self.assertEqual(shown[0]["source"], "S1")
        self.assertEqual(shown[0]["relation_anchors"], [{"quote": "Units: tonnes"}])
        self.assertEqual((shown[0]["qualifier"], shown[0]["publication_date"]), ("about", "2026"))
        self.assertFalse({"source_id", "chunk_id", "claim_id", "report_label"} & shown[0].keys())
        self.assertNotIn("unit_doubt", shown[0])
        raw["unit"] = "litres"
        self.assertTrue(selection.selection_input_rows([raw])[0]["unit_doubt"])

    def test_historical_report_bytes_and_frozen_unit_marks(self):
        plan, chosen, candidates = legacy_report()
        old = core.render(plan, chosen, candidates)
        marked = core.render(dict(plan, unit_doubts=["E1"]), chosen, candidates)
        self.assertEqual(hashlib.sha256(old).hexdigest(),
                         "04de5798689eb7af526cd0ef262fe813ed473bfaf9a108f5b102aef9f26b7144")
        self.assertEqual(hashlib.sha256(marked).hexdigest(),
                         "4d3047f5063f482841dc110bee388c9c81d4348e3e01f08952f7ab7726dc4903")
        self.assertNotIn("单位待核".encode(), old)
        self.assertIn("单位待核".encode(), marked)

    def test_groups_follow_source_order_and_keep_units_and_sources_separate(self):
        atoms = dict([atom(4, "table 1/row 2"), atom(1, "paragraph 1/chars 10-20"),
                      atom(3, "table 1/row 1"), atom(2, "paragraph 1/chars 0-10"),
                      atom(5, "table 1/row 1", source_hash="another")])
        ids, groups = selection.selection_groups(atoms)
        mapped = [[ids[int(row["id"])] for row in group["atoms"]] for group in groups]
        self.assertEqual(mapped, [[atom(5, "")[0]], [atom(2, "")[0], atom(1, "")[0]],
                                  [atom(3, "")[0], atom(4, "")[0]]])

    def test_markdown_and_word_table_rows_with_character_ranges_stay_together(self):
        atoms = dict([atom(1, "line 10/chars 0-20", quote="| a | b |"),
                      atom(2, "line 11", quote="| c | d |"),
                      atom(3, "word/table 1/row 1/chars 0-20"),
                      atom(4, "word/table 1/row 2")])
        ids, groups = selection.selection_groups(atoms)
        mapped = [{ids[int(row["id"])] for row in group["atoms"]} for group in groups]
        self.assertEqual(mapped, [{atom(1, "")[0], atom(2, "")[0]},
                                  {atom(3, "")[0], atom(4, "")[0]}])

    def test_split_table_any_included_keeps_every_row_and_reason(self):
        atoms = dict(atom(i, f"table 1/row {i}") for i in range(1, 5))
        stages = []
        def model(prompt, payload):
            if "groups" in payload:
                stages.append("groups")
                return {"decisions": {g["id"]: dict(include=g["id"] == "1", reason="part " + g["id"])
                                      for g in payload["groups"]}}
            stages.append("atoms")
            return {"roles": {r["id"]: "direct" if int(r["id"]) % 2 else "indirect"
                              for r in payload["atoms"]}}
        with TemporaryDirectory() as tmp, patch.object(contracts, "ATOM_OUTPUT_TOKENS", 160):
            request = dict(run="r", objective="中文研究问题")
            policy = selection.selection_policy(None)
            decisions, receipts = selection.review_selection(Path(tmp), request, model, atoms, policy)
            self.assertEqual(set(decisions), set(atoms))
            self.assertTrue(all(row["role"] != "exclude" and row["reason"] == "part 1"
                                for row in decisions.values()))
            core.validate_receipts(receipts, decisions)
            self.assertEqual(selection.review_selection(Path(tmp), request,
                lambda *_: self.fail("checkpoint should be reused"), atoms, policy), (decisions, receipts))
            self.assertEqual(stages.count("groups"), 1)

    def test_truncated_single_group_is_split_and_rejoined(self):
        atoms = dict(atom(i, f"table 1/row {i}") for i in range(1, 5))
        calls = []
        def model(prompt, payload):
            if "groups" in payload:
                group, = payload["groups"]
                calls.append(len(group["atoms"]))
                if len(group["atoms"]) > 2:
                    raise host.OutputTruncated("fixture")
                included = any(row["summary"] == "4" for row in group["atoms"])
                return {"decisions": {group["id"]: dict(include=included, reason="yes" if included else "no")}}
            return {"roles": {row["id"]: "direct" for row in payload["atoms"]}}
        with TemporaryDirectory() as tmp:
            request = dict(run="r", objective="Question")
            result, receipts = selection.review_selection(Path(tmp), request, model, atoms,
                                                          selection.selection_policy(None))
            self.assertEqual(calls, [4, 2, 2])
            self.assertTrue(all(row == dict(role="direct", reason="yes") for row in result.values()))
            core.validate_receipts(receipts, result)

    def test_retry_feedback_names_the_missing_and_unknown_ids(self):
        atoms = dict([atom(1, "paragraph 1"), atom(2, "paragraph 2")])
        errors = []
        def model(prompt, payload):
            if "groups" in payload:
                errors.append(payload["validation_feedback"])
                return {"decisions": {"0": dict(include=True, reason="yes"), "7": dict(include=True, reason="yes")}
                        if len(errors) == 1 else
                        {g["id"]: dict(include=True, reason="yes") for g in payload["groups"]}}
            return {"roles": {row["id"]: "direct" for row in payload["atoms"]}}
        with TemporaryDirectory() as tmp:
            selection.review_selection(Path(tmp), dict(run="r", objective="Question"), model, atoms,
                                       selection.selection_policy(None))
        self.assertIn("missing: 1", errors[1])
        self.assertIn("unknown: 7", errors[1])

    def test_progress_names_the_group_and_classification_steps(self):
        self.assertEqual(jobs.model_step("selection_queued", selection.SELECTION_PROMPT, {"groups": []}),
                         "相关信息 · 整组判断")
        self.assertEqual(jobs.model_step("selection_queued", selection.SELECTION_ROLES, {"atoms": []}),
                         "相关信息 · 分类")

    def test_estimate_counts_group_judgments_and_classification(self):
        atoms = dict(atom(i, f"paragraph {i}") for i in range(1, 6))
        self.assertEqual(selection.estimated_calls(atoms), 2)

    def test_invalid_group_and_role_are_retried_and_transport_errors_propagate(self):
        atoms = dict([atom(1, "paragraph 1")])
        seen = []
        def model(prompt, payload):
            stage = "groups" if "groups" in payload else "atoms"
            seen.append((stage, payload["validation_feedback"]))
            if len(seen) == 1:
                return {"decisions": {}}
            if stage == "groups":
                return {"decisions": {"0": dict(include=True, reason="English reason")}}
            if len(seen) == 3:
                return {"roles": {"0": "exclude"}}
            return {"roles": {"0": "indirect"}}
        with TemporaryDirectory() as tmp:
            request = dict(run="r", objective="中文问题")
            result, _ = selection.review_selection(Path(tmp), request, model, atoms, selection.selection_policy(None))
            self.assertEqual(result[next(iter(atoms))], dict(role="indirect", reason="English reason"))
            self.assertTrue(seen[1][1] and seen[3][1])
        with TemporaryDirectory() as tmp:
            def offline(*_):
                raise host.ModelTransportError("offline")
            with self.assertRaises(host.ModelTransportError):
                selection.review_selection(Path(tmp), request, offline, atoms, selection.selection_policy(None))
