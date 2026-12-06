"""Focused verification ledger and downstream snapshot regression tests."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_synthesize import project, retrieval, TASK, s
import common
import information
import retrieve
from research_app import workflow as app


class VerificationRecords(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = project(Path(temp.name) / "project")
        retrieval(self.root, "R")
        self.atoms = retrieve.read_publication(self.root, "R-catalog")[2]
        self.target, self.support = [next(eid for eid, row in self.atoms.items()
                                          if row["source"] == path and row["value"])
                                     for path in ("sources/a.txt", "sources/b.txt")]
        self.ledger = self.root / "library/verification.jsonl"

    def record(self, status="partially_verified", supporting=None, contradicting=None):
        return information.record_verification(self.root, "R-catalog", self.target, status,
              [self.support] if supporting is None else supporting,
              [] if contradicting is None else contradicting, "Researcher explicitly assessed the source claims.")

    def test_append_and_supersede_without_rewriting_evidence(self):
        original = common.file_digest(self.root/"output/R-catalog/evidence.jsonl")[0]
        first = self.record()
        before = self.ledger.read_bytes()
        second = self.record("contradicted", supporting=[], contradicting=[self.support])
        self.assertTrue(self.ledger.read_bytes().startswith(before))
        self.assertEqual(second["supersedes"], first["id"])
        self.assertEqual(information.verification_context(self.root, self.atoms)["judgments"][self.target], second)
        self.assertEqual(common.file_digest(self.root/"output/R-catalog/evidence.jsonl")[0], original)
        self.assertEqual(self.atoms[self.target]["status"], "unverified")

    def test_reject_unknown_self_conflicting_or_unsupported_references(self):
        for supporting, counter in [(["unknown"], []), ([self.target], []),
                                    ([self.support], [self.support]), ([], [])]:
            with self.subTest(supporting=supporting, counter=counter):
                with self.assertRaises(ValueError):
                    self.record("verified", supporting, counter)
        self.assertFalse(self.ledger.exists())

    def test_scope_and_exact_evidence_version(self):
        self.record()
        self.assertEqual(information.verification_context(self.root, {self.target:self.atoms[self.target]}), {})
        changed = dict(self.atoms)
        changed[self.target] = dict(changed[self.target], qualifier="different")
        self.assertEqual(information.verification_context(self.root, changed), {})
        selected = retrieve.read_publication(self.root, "R")[2]
        self.assertIn(self.target, information.verification_context(self.root, selected)["judgments"])

    def test_explicit_same_origin_and_chain_integrity(self):
        row = information.record_origin(self.root, "R-catalog", [self.target, self.support],
                                        "Explicit original report citation", "Researcher checked the attribution.")
        context = information.verification_context(self.root, self.atoms)
        self.assertEqual(context["origins"][self.target]["origin_id"], row["origin_id"])
        self.assertEqual(context["origins"][self.support]["origin_id"], row["origin_id"])
        self.assertIsNone(self.atoms[self.target]["origin_id"])
        self.ledger.write_bytes(self.ledger.read_bytes().replace(b"checked", b"guessed"))
        with self.assertRaises(ValueError):
            information.verification_records(self.root)

    def test_same_origin_invalidates_prior_corroboration_and_rejects_recertification(self):
        first = self.record("verified")
        information.record_origin(self.root, "R-catalog", [self.target, self.support],
                                  "Explicit common report", "Both reproduce the same original.")
        self.assertNotIn(self.target, information.verification_context(self.root, self.atoms)["judgments"])
        self.assertEqual(information.verification_records(self.root)[0]["id"], first["id"])
        with self.assertRaisesRegex(ValueError, "same origin"):
            self.record("verified")

    def test_withdraw_origin_does_not_restore_invalidated_judgement(self):
        self.record("verified")
        information.record_origin(self.root, "R-catalog", [self.target, self.support],
                                  "Common origin", "Known same origin")
        information.record_origin(self.root, "R-catalog", [self.target], None, "Attribution was incorrect")
        context = information.verification_context(self.root, self.atoms)
        self.assertNotIn(self.target, context["origins"])
        self.assertNotIn(self.target, context["judgments"])
        self.record("verified")
        self.assertIn(self.target, information.verification_context(self.root, self.atoms)["judgments"])

    def test_section_receives_only_applicable_frozen_records(self):
        self.record()
        full = information.verification_context(self.root, self.atoms)
        self.assertEqual(information.restrict_context(full, self.atoms), full)
        self.assertEqual(information.restrict_context(full, {self.target: self.atoms[self.target]}), {})

    def test_app_submission_uses_current_catalog_and_revision(self):
        state = dict(revision=2, phase="evidence_review", catalog_run="R-catalog")
        app.save(self.root / "state.json", state)
        record = dict(evidence_id=self.target, status="partially_verified", supporting=[self.support],
                      contradicting=[], reason="Explicit researcher judgement")
        with self.assertRaises(ValueError):
            app.record_information_review(self.root, 1, "R-catalog", "verification", record)
        with self.assertRaises(ValueError):
            app.record_information_review(self.root, 2, "other", "verification", record)
        result = app.record_information_review(self.root, 2, "R-catalog", "verification", record)
        self.assertEqual(app.read_project(self.root)["revision"], 3)
        self.assertEqual(information.verification_records(self.root), [result])

    def test_downstream_freezes_current_context(self):
        first = self.record()
        s.prepare(self.root, "R", "s", TASK)
        app.analyze.prepare(self.root, "R", None, "a",
                           dict(objective="Oil", language="en", scope_confirmation="Confirmed"))
        self.record("contradicted", supporting=[], contradicting=[self.support])
        synth = common.load_record(self.root/"output/.synthesize-s/request.json")
        analysis, research, evidence = app.analyze.context(self.root, "a")
        self.assertEqual(synth["verification"]["judgments"][self.target], first)
        self.assertEqual(analysis["verification"], synth["verification"])
        payload = app.analysis_payload(self.root, analysis, research, evidence)
        self.assertEqual(payload["verification"], analysis["verification"])


if __name__ == "__main__":
    unittest.main()
