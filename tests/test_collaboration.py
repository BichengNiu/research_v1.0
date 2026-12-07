from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
import time
import unittest
from research_app.workflow import collaboration as c

ISSUE = dict(severity="critical", target="E1", problem="Wrong year", evidence="2027", suggestion="Correct year")


class CollaborationTests(unittest.TestCase):
    def test_independent_parallel_reviews_and_resume(self):
        barrier = Barrier(2, timeout=2)
        calls = []
        def model(prompt, payload):
            calls.append(prompt)
            if prompt.startswith("COLLABORATION independent"):
                self.assertNotIn("issues", payload)
                barrier.wait()
                return {"issues": []}
            return {"year": 2027}
        with TemporaryDirectory() as temp:
            kwargs = dict(stage="test", checkpoint=Path(temp))
            self.assertEqual(c.run(model, "produce", {"source": "2027"}, **kwargs), {"year": 2027})
            self.assertEqual(len(calls), 3)
            self.assertEqual(c.run(lambda *_: self.fail("cache miss"), "produce", {"source": "2027"}, **kwargs), {"year": 2027})

    def model(self, *, reject=False, unresolved=False):
        def model(prompt, payload):
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": [ISSUE] if "source fidelity" in prompt else []}
            if prompt.startswith("COLLABORATION cross"):
                return {"opinions": {key: dict(status="support", reason="Source confirms") for key in payload["issues"]}}
            if prompt.startswith("COLLABORATION main"):
                return {"result": {"year": 2027}, "decisions": {key: dict(status="reject" if reject else "accept", reason="Source") for key in payload["issues"]}}
            if prompt.startswith("COLLABORATION targeted"):
                return {"checks": {key: dict(status="unresolved" if unresolved else "resolved", reason="Source") for key in payload["issues"]}, "regressions": []}
            return {"year": 2026}
        return model

    def test_material_issue_corrected_and_verified(self):
        self.assertEqual(c.run(self.model(), "produce", {}, stage="test"), {"year": 2027})

    def test_critical_rejection_blocks(self):
        with self.assertRaises(c.ReviewBlocked):
            c.run(self.model(reject=True), "produce", {}, stage="test")

    def test_synthesis_false_critical_requires_both_source_verifications(self):
        source = {"E1": {"quote": "GDP fell 0.3 percent."}, "E2": {"quote": "Date: 2025-04-30"}}
        false_issue = dict(severity="critical", target="E1", problem="E1 contains only a date",
                           evidence="Date: 2025-04-30", suggestion="Remove 0.3")
        result = {"value": "0.3", "source": "E1"}
        for unresolved in (False, True):
            for status in ("reject", "partial"):
                seen = []
                def model(prompt, data):
                    if prompt.startswith("COLLABORATION independent"):
                        return {"issues": [false_issue] if "source fidelity" in prompt else []}
                    if prompt.startswith("COLLABORATION main"):
                        self.assertIn("never partially", prompt)
                        self.assertIn("fully correct the real defect", prompt)
                        if status == "partial":
                            return {"reject:A1": {"status": "partial"}}
                        return {"reject:A1": "E1 states GDP fell 0.3 percent."}
                    if prompt.startswith("COLLABORATION targeted"):
                        seen.append(prompt)
                        return {"checks": {"A1": {"status": "unresolved" if unresolved else "resolved",
                                                  "reason": "Check E1 exact quote"}}, "regressions": []}
                    return result
                if status == "reject" and not unresolved:
                    self.assertEqual(c.run(model, "produce", source, stage="synthesis"), result)
                    self.assertEqual(len(seen), 2)
                else:
                    with self.assertRaises(c.ReviewBlocked):
                        c.run(model, "produce", source, stage="synthesis")
                    self.assertEqual(len(seen), 6 if status == "reject" else 0)

    def test_synthesis_clean_or_major_only_uses_one_reviewer(self):
        for severity, expected in ((None, 2), ("major", 4), ("critical", 5)):
            calls = []
            audit = {}
            def model(prompt, data):
                calls.append(prompt)
                if prompt.startswith("COLLABORATION independent"):
                    self.assertIn("logical support", prompt)
                    return {"issues": [] if severity is None else [dict(ISSUE, severity=severity)]}
                if prompt.startswith("COLLABORATION main"):
                    return {"year": 2027}
                if prompt.startswith("COLLABORATION targeted"):
                    return {"checks": {key: {"status": "resolved", "reason": "Source confirms"}
                                       for key in data["issues"]}, "regressions": []}
                return {"year": 2027 if severity is None else 2026}
            self.assertEqual(c.run(model, "produce", {}, stage="synthesis", audit=audit), {"year": 2027})
            self.assertEqual(len(calls), expected)
            self.assertNotIn("review-B", audit["steps"])
            self.assertEqual("verify-B" in audit["steps"], severity == "critical")

    def test_synthesis_program_critical_cannot_be_rejected(self):
        def model(prompt, data):
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": []}
            if prompt.startswith("COLLABORATION main"):
                return {"reject:P1": "Wrong year is fine"}
            return {"year": 2026}
        with self.assertRaisesRegex(c.ReviewBlocked, "关键错误"):
            c.run(model, "produce", {}, stage="synthesis", required_issues=[ISSUE])

    def test_synthesis_patch_replaces_only_original_block_positions(self):
        draft = {"title": "T", "blocks": [{"text": "a"}, {"text": "b"}, {"text": "c"}],
                 "abstract": ["old"], "limitations": []}
        changed = c.apply_synthesis_changes(draft, {"block:0": [{"text": "A"}], "block:2": [],
                                                    "block:3": [{"text": "d"}], "abstract": ["new"]})
        self.assertEqual(changed, {"title": "T", "blocks": [{"text": "A"}, {"text": "b"}, {"text": "d"}],
                                   "abstract": ["new"], "limitations": []})
        self.assertEqual(draft["blocks"], [{"text": "a"}, {"text": "b"}, {"text": "c"}])
        for patch in ({"unknown": 1}, {"blocks": []}, {"block:4": []},
                      {"block:01": []}, {"block:0": {"text": "A"}}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                c.apply_synthesis_changes(draft, patch)

    def test_synthesis_patch_does_not_duplicate_unchanged_neighbor(self):
        a = {"kind": "paragraph", "claims": [{"text": "A", "evidence_ids": ["E1"]}]}
        b = {"kind": "paragraph", "claims": [{"text": "B", "evidence_ids": ["E2"]}]}
        revised = {"kind": "paragraph", "claims": [{"text": "Revised A", "evidence_ids": ["E1"]}]}
        draft = {"blocks": [a, b]}
        self.assertEqual(c.apply_synthesis_changes(draft, {"block:0": [revised, b]})["blocks"],
                         [revised, b])
        self.assertEqual(c.apply_synthesis_changes(draft, {"block:1": [a, revised]})["blocks"],
                         [a, revised])
        self.assertEqual(c.apply_synthesis_changes(draft, {"block:0": [revised, revised]})["blocks"],
                         [revised, b])
        different = {"kind": "paragraph", "claims": [{"text": "B", "evidence_ids": ["E3"]}]}
        self.assertEqual(c.apply_synthesis_changes(draft, {"block:0": [revised, different]})["blocks"],
                         [revised, different, b])
        self.assertEqual(c.apply_synthesis_changes({"blocks": [a, a, b]},
                         {"block:2": [revised]})["blocks"], [a, a, revised])
        self.assertEqual(draft["blocks"], [a, b])

    def test_synthesis_block_revision_has_no_overlapping_child_addresses(self):
        draft = {"blocks": [{"kind": "paragraph", "claims": [{"text": "A"}, {"text": "B"}]},
                            {"kind": "paragraph", "claims": [{"text": "D"}]}],
                 "abstract": [{"text": "A"}, {"text": "B"}]}
        changed = c.apply_synthesis_changes(draft, {
            "block:0": [{"kind": "paragraph", "claims": [{"text": "A"}, {"text": "C"}]}],
            "abstract": [{"text": "A"}, {"text": "C"}],
        })
        self.assertEqual(changed["blocks"][0]["claims"], [{"text": "A"}, {"text": "C"}])
        self.assertEqual(changed["blocks"][1], draft["blocks"][1])
        self.assertEqual(changed["abstract"], [{"text": "A"}, {"text": "C"}])
        self.assertEqual(draft["blocks"][0]["claims"][1], {"text": "B"})
        for patch in ({"claim:0:1": {"text": "C"}}, {"claim:0:1": {"text": "C"}, "block:0": []},
                      {"abstract:1": {"text": "C"}}, {"abstract:1": {"text": "C"}, "abstract": []}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                c.apply_synthesis_changes(draft, patch)

    def test_synthesis_patch_targets_are_exact_and_refreshed_after_insert(self):
        draft = {"blocks": [{"kind": "heading", "level": 2, "title": "Heading"},
                            {"kind": "paragraph", "claims": [{"text": "A"}, {"text": "B"}]}],
                 "abstract": [{"text": "A"}]}
        self.assertEqual(c.synthesis_patch_targets(draft),
                         {"block_arrays": ["block:0", "block:1", "block:2"]})
        edited = c.apply_synthesis_changes(draft, {"block:0": []})
        self.assertEqual(c.synthesis_patch_targets(edited)["block_arrays"], ["block:0", "block:1"])

    def test_synthesis_omission_patch_preserves_other_reasons(self):
        a, b = "E" + "a" * 24, "E" + "b" * 24
        draft = {"omissions": {a: "old reason", b: "keep"}}
        self.assertEqual(c.apply_synthesis_changes(draft, {"omission:" + a: "new reason"}),
                         {"omissions": {a: "new reason", b: "keep"}})
        self.assertEqual(draft["omissions"][a], "old reason")
        with self.assertRaises(ValueError):
            c.apply_synthesis_changes(draft, {"omissions": {}, "omission:" + a: "new"})

    def test_verification_ignores_only_exact_redundant_target(self):
        material = {"A1": ISSUE}
        def response(target):
            return {"checks": {"A1": {"status": "resolved", "reason": "Source confirms",
                                       "target": target}}, "regressions": []}
        self.assertEqual(c._verification(response(ISSUE["target"]), material)["checks"],
                         {"A1": {"status": "resolved", "reason": "Source confirms"}})
        with self.assertRaises(c.ReviewBlocked):
            c._verification(response("different target"), material)

    def test_unresolved_issue_blocks(self):
        with self.assertRaises(c.ReviewBlocked) as error:
            c.run(self.model(unresolved=True), "produce", {}, stage="test")
        issue = error.exception.issues["A1"]
        self.assertEqual(issue["evidence"], "2027")
        self.assertEqual(issue["suggestion"], "Correct year")
        self.assertEqual(issue["verification"]["A"]["status"], "unresolved")

    def test_invalid_review_blocks(self):
        with self.assertRaises(c.ReviewBlocked):
            c.run(lambda *_: {"year": 2027}, "produce", {}, stage="test")

    def test_bounded_transport(self):
        active = peak = 0
        lock = Lock()
        def model():
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(.02)
            with lock:
                active -= 1
        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(lambda _: c.bounded(model)(), range(12)))
        self.assertEqual(peak, 4)

    def test_tampered_checkpoint_blocks(self):
        with TemporaryDirectory() as temp:
            kwargs = dict(stage="test", checkpoint=Path(temp))
            c.run(self.model(), "produce", {}, **kwargs)
            path = next(Path(temp).rglob("draft.json"))
            path.write_text('{"payload":{},"checksum":"bad"}')
            with self.assertRaises(c.CheckpointCorrupt):
                c.run(self.model(), "produce", {}, **kwargs)

    def test_interrupted_review_resumes_completed_peer_only(self):
        calls = []
        def model(prompt, payload):
            if prompt.startswith("COLLABORATION independent"):
                role = "A" if "source fidelity" in prompt else "B"
                calls.append(role)
                if role == "B" and calls.count("B") == 1:
                    raise ValueError("Connection interrupted")
                return {"issues": []}
            calls.append("draft")
            return {"year": 2027}
        with TemporaryDirectory() as temp:
            options = dict(stage="test", checkpoint=Path(temp))
            with self.assertRaisesRegex(ValueError, "Connection interrupted"):
                c.run(model, "produce", {}, **options)
            self.assertEqual(c.run(model, "produce", {}, **options), {"year": 2027})
            self.assertEqual(calls.count("draft"), 1)
            self.assertEqual(calls.count("A"), 1)
            self.assertEqual(calls.count("B"), 2)

    def test_synthesis_invalid_review_retries_only_failed_step(self):
        calls = []
        def model(prompt, payload):
            if prompt.startswith("COLLABORATION independent"):
                role = "A" if "source fidelity" in prompt else "B"
                calls.append(role)
                if role == "A" and calls.count("A") == 1:
                    return {"issues": [{k: v for k, v in ISSUE.items() if k != "suggestion"}]}
                if role == "A":
                    self.assertIn("suggestion", payload["validation_feedback"])
                return {"issues": []}
            calls.append("draft")
            return {"year": 2027}
        with TemporaryDirectory() as temp:
            options = dict(stage="synthesis", checkpoint=Path(temp))
            self.assertEqual(c.run(model, "produce", {}, **options), {"year": 2027})
            self.assertCountEqual(calls, ["draft", "A", "A"])

    def test_synthesis_retains_resolved_issues_and_only_revises_pending(self):
        calls = []
        issues = [dict(ISSUE, severity="major", target="year"),
                  dict(ISSUE, severity="major", target="month", problem="Wrong month")]
        def model(prompt, data):
            if prompt.startswith("COLLABORATION independent"):
                calls.append("review")
                return {"issues": issues}
            if prompt.startswith("COLLABORATION main"):
                calls.append(("repair", sorted(data["issues"])))
                if "A1" in data["issues"]:
                    return {"year": 2027}
                self.assertEqual(data["draft"], {"year": 2027, "month": 1})
                self.assertIn("verification", data["issues"]["A2"])
                return {"month": 2}
            if prompt.startswith("COLLABORATION targeted"):
                calls.append(("verify", sorted(data["issues"])))
                rows = {key: {"status": "resolved" if key == "A1" or data["verdict"]["result"]["month"] == 2
                              else "unresolved", "reason": "Source comparison"} for key in data["issues"]}
                return {"checks": rows, "regressions": []}
            calls.append("draft")
            return {"year": 2026, "month": 1}
        audit = {}
        with TemporaryDirectory() as temp:
            options = dict(stage="synthesis", checkpoint=Path(temp), audit=audit)
            expected = {"year": 2027, "month": 2}
            self.assertEqual(c.run(model, "produce", {}, **options), expected)
            self.assertEqual(calls, ["draft", "review", ("repair", ["A1", "A2"]),
                ("verify", ["A1", "A2"]), ("repair", ["A2"]), ("verify", ["A2"])])
            self.assertEqual(audit["material"], 2)
            self.assertEqual(set(audit["decisions"]), {"A1", "A2"})
            self.assertEqual(c.run(lambda *_: self.fail("accepted stage re-executed"), "produce", {}, **options), expected)

    def test_disagreement_reaches_main_with_both_opinions(self):
        seen = []
        def model(prompt, payload):
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": [ISSUE] if "source fidelity" in prompt else
                        [dict(ISSUE, severity="minor", target="P1", problem="Stylistic preference")]}
            if prompt.startswith("COLLABORATION cross"):
                seen.extend(payload["issues"])
                return {"opinions": {key: {"status": "oppose" if key == "A1" else "support",
                                           "reason": "Independent evaluation"}
                                     for key in payload["issues"]}}
            if prompt.startswith("COLLABORATION main"):
                self.assertEqual(payload["debate"]["B"]["A1"]["status"], "oppose")
                self.assertEqual(payload["debate"]["A"], {})
                return {"result": {"year": 2027}, "decisions": {
                    "A1": {"status": "accept", "reason": "The original source gives 2027"},
                    "B1": {"status": "reject", "reason": "User requested current wording"}}}
            if prompt.startswith("COLLABORATION targeted"):
                self.assertEqual(set(payload["issues"]), {"A1"})
                self.assertEqual(set(payload["verdict"]["decisions"]), {"A1"})
                return {"checks": {"A1": {"status": "resolved", "reason": "Source confirms 2027"}}, "regressions": []}
            return {"year": 2026}
        self.assertEqual(c.run(model, "produce", {"source": "2027"}, stage="test"), {"year": 2027})
        self.assertCountEqual(seen, ["A1"])

    def test_retry_identity_does_not_reuse_failed_attempt(self):
        calls = []
        def model(prompt, payload):
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": []}
            calls.append(prompt)
            return {"year": 2027}
        with TemporaryDirectory() as temp:
            args = dict(stage="test", checkpoint=Path(temp))
            c.run(model, "produce", {}, **args, attempt=0)
            c.run(model, "produce", {}, **args, attempt=1)
            c.run(model, "produce", {}, **args, attempt=1)
            self.assertEqual(calls, ["produce", "produce"])

    def test_model_identity_changes_checkpoint(self):
        with TemporaryDirectory() as temp:
            calls = []
            def model(prompt, payload):
                calls.append(prompt)
                return {"issues": []} if prompt.startswith("COLLABORATION independent") else {"year": 2027}
            options = dict(stage="test", checkpoint=Path(temp))
            c.run(c.bounded(model, identity=["a", "low"]), "produce", {}, **options)
            c.run(c.bounded(model, identity=["b", "high"]), "produce", {}, **options)
            self.assertEqual(len(calls), 6)

    def test_invalid_draft_never_calls_reviewers(self):
        calls = []
        def model(prompt, payload):
            calls.append(prompt)
            return {"bad": True}
        with self.assertRaises(c.ReviewBlocked):
            c.run(model, "produce", {}, stage="test", expected={"year": "str"})
        self.assertEqual(calls, ["produce"])

    def test_revision_regression_blocks(self):
        original = self.model()
        def model(prompt, payload):
            result = original(prompt, payload)
            if prompt.startswith("COLLABORATION targeted"):
                result["regressions"] = [dict(ISSUE, problem="New unsupported claim")]
            return result
        with self.assertRaisesRegex(c.ReviewBlocked, "新的重大问题"):
            c.run(model, "produce", {}, stage="test")

    def test_unresolved_issues_and_regressions_are_both_reported(self):
        original = self.model(unresolved=True)
        def model(prompt, payload):
            result = original(prompt, payload)
            if prompt.startswith("COLLABORATION targeted"):
                result["regressions"] = [dict(ISSUE, problem="New unsupported claim")]
            return result
        with self.assertRaises(c.ReviewBlocked) as error:
            c.run(model, "produce", {}, stage="test")
        self.assertIn("重大问题尚未解决", str(error.exception))
        self.assertIn("新的重大问题", str(error.exception))
        self.assertEqual(error.exception.issues["A1"]["verification"]["A"]["status"], "unresolved")
        self.assertEqual(error.exception.issues["A-new-1"]["problem"], "New unsupported claim")

    def test_receipt_binds_result_and_review_steps(self):
        with TemporaryDirectory() as temp:
            audit = {}
            result = c.run(self.model(), "produce", {}, stage="test", checkpoint=Path(temp), audit=audit)
            self.assertEqual(audit["result_hash"], c.key(result))
            self.assertEqual(audit["issues"], 1)
            self.assertIn("review-A", audit["steps"])
            self.assertIn("verify-B", audit["steps"])
            path = next(Path(temp).rglob("receipt.json"))
            self.assertEqual(c.key(c.load_record(path)), audit["receipt_hash"])
            path.write_text('{"payload":{},"checksum":"bad"}')
            with self.assertRaises(c.CheckpointCorrupt):
                c.run(self.model(), "produce", {}, stage="test", checkpoint=Path(temp))

    def test_seeded_draft_reuses_first_extraction_and_verification_has_no_old_draft(self):
        original = self.model()
        prompts = []
        def model(prompt, payload):
            prompts.append(prompt)
            if prompt.startswith("COLLABORATION targeted"):
                self.assertNotIn("draft", payload)
                self.assertNotIn("debate", payload)
                self.assertIn("verdict", payload)
            self.assertTrue(prompt.startswith("COLLABORATION"))
            return original(prompt, payload)
        with TemporaryDirectory() as temp:
            result = c.run(model, "produce", {}, stage="test", checkpoint=Path(temp), initial={"year": 2026})
            self.assertEqual(result, {"year": 2027})
            self.assertFalse(list(Path(temp).rglob("draft.json")))
            self.assertEqual(len(prompts), 6)

    def test_minor_only_review_does_not_trigger_revision(self):
        calls = []
        def model(prompt, data):
            calls.append(prompt)
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": [dict(ISSUE, severity="preference")]}
            self.assertEqual(prompt, "produce")
            return {"year": 2027}
        audit = {}
        self.assertEqual(c.run(model, "produce", {}, stage="test", audit=audit), {"year": 2027})
        self.assertEqual(len(calls), 3)
        self.assertEqual(audit["issues"], 2)
        self.assertEqual(audit["material"], 0)

    def test_program_issue_never_enters_debate(self):
        calls = []
        def model(prompt, data):
            calls.append(prompt)
            if prompt.startswith("COLLABORATION independent"):
                return {"issues": []}
            return self.model()(prompt, data)
        self.assertEqual(c.run(model, "produce", {}, stage="test", initial={"year": 2026},
                               required_issues=[ISSUE]), {"year": 2027})
        self.assertFalse(any(p.startswith("COLLABORATION cross") for p in calls))
        self.assertEqual(len(calls), 5)
