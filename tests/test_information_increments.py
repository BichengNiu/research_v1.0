"""Increment assessment contract and regression tests over frozen source catalogs."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from time import monotonic

from research_core import analyze
from research_core import information
from research_core import document
from research_app.stages import analysis as analysis_mod
from research_app.search import related_candidates
from test_synthesize import project, retrieval
from research_core import common
from research_core import increments
from research_core import retrieve


class InformationIncrements(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = project(Path(temp.name) / "project")
        retrieval(self.root, "old")
        self.old = retrieve.read_publication(self.root, "old-catalog")[2]
        path = self.root / "sources/a.txt"
        path.write_text(path.read_text(encoding="utf-8").replace("6.5%", "7.2%"), encoding="utf-8")
        retrieval(self.root, "new")
        self.current = retrieve.read_publication(self.root, "new-catalog")[2]

    def test_changed_only_and_resume(self):
        calls = []
        def model(_, payload):
            calls.append(payload)
            return {eid: dict(relation="pending", related_ids=[], increment="", reason="Needs review")
                                  for eid in payload["targets"]}
        start = monotonic()
        result = increments.assess(self.root, "old-catalog", "new-catalog", model, related_candidates)
        expected = increments.changed(self.old, self.current)
        self.assertEqual(set(result["decisions"]), set(expected))
        self.assertTrue(calls)
        model_targets = {eid for eid, row in result["decisions"].items() if row["method"] == "model"}
        self.assertEqual(sorted(common.canonical(row["atom"]) for payload in calls
                                for row in payload["targets"].values()),
                         sorted(common.canonical(increments.compact(expected[eid])) for eid in model_targets))
        self.assertTrue(all(eid.startswith("T") and eid[1:].isdigit()
                            for payload in calls for eid in payload["targets"]))
        self.assertTrue(all(cid.startswith("C") and cid[1:].isdigit()
                            for payload in calls for target in payload["targets"].values()
                            for cid in target["candidates"]))
        self.assertTrue(any(row["relation"] == "duplicate" and row["method"] == "exact" for row in result["decisions"].values()))
        previous = common.file_digest(self.root / "output/old-catalog/evidence.jsonl")[0]
        self.assertEqual(increments.assess(self.root, "old-catalog", "new-catalog",
                         lambda *_: self.fail("repeated model call"), related_candidates), result)
        self.assertEqual(increments.context(self.root, "new", self.current)["decisions"], result["decisions"])
        self.assertEqual(common.file_digest(self.root / "output/old-catalog/evidence.jsonl")[0], previous)
        print("INCREMENT_PROFILE", {"targets": len(expected), "model_calls":len(calls),
                                    "elapsed_ms": round((monotonic()-start)*1000,2), **result["metrics"]})

    def test_all_relations_and_incomplete_candidate_gate(self):
        for relation in increments.LABELS:
            ids = [] if relation in {"new", "pending"} else ["b:old"]
            row = dict(relation=relation, related_ids=ids, increment="" if relation in {"duplicate", "pending"} else "New detail", reason="Reason")
            self.assertEqual(increments.decision(row, {"b:old"}, True), row)
        with self.assertRaisesRegex(ValueError, "complete"):
            increments.decision(dict(relation="new", related_ids=[], increment="New", reason="Reason"), {}, False)
        with self.assertRaises(ValueError):
            increments.decision(dict(relation="correction", related_ids=["unknown"], increment="New", reason="Reason"), {"b:old"}, True)

    def test_correction_requires_one_latest_prior_and_same_period_is_not_update(self):
        target = dict(next(iter(self.current.values())), original_institution="BEA",
                      indicator="GDP", reference_period="2025Q1", unit="%", basis="annualized",
                      geography="US", qualifier=None, value="0.5", publication_date="2025-06-26")
        first = dict(target, value="0.3", publication_date="2025-04-30")
        second = dict(target, value="0.2", publication_date="2025-05-29")
        candidates = {"C1": ("old", first), "C2": ("old", second)}
        args = dict(target=target, candidates=candidates, entries={}, origins={})
        row = dict(relation="correction", related_ids=["C2"], increment="0.2 to 0.5", reason="Revised")
        self.assertEqual(increments.decision(row, candidates, True, **args), row)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            increments.decision(dict(row, related_ids=["C1", "C2"]), candidates, True, **args)
        with self.assertRaisesRegex(ValueError, "latest preceding estimate: C2"):
            increments.decision(dict(row, related_ids=["C1"]), candidates, True, **args)
        with self.assertRaisesRegex(ValueError, "same observation period"):
            increments.decision(dict(row, relation="update"), candidates, True, **args)
        later = dict(target, reference_period="2025Q2")
        self.assertEqual(increments.decision(dict(row, relation="update"), candidates, True,
                                             **dict(args, target=later))["relation"], "update")

    def test_new_rejects_existing_numeric_series_across_periods(self):
        prior = dict(next(iter(self.current.values())), original_institution="BEA",
                     indicator="GDP", reference_period="2025Q1", unit="%", basis="annualized",
                     geography="US", qualifier=None, value="0.5")
        target = dict(prior, reference_period="2025Q2", value="3.0")
        candidates = {"C1": ("old", prior)}
        row = dict(relation="new", related_ids=[], increment="GDP 3.0%", reason="New period")
        with self.assertRaisesRegex(ValueError, "existing numeric series.*C1"):
            increments.decision(row, candidates, True, target=target, candidates=candidates)
        self.assertEqual(increments.decision(row, candidates, True,
                         target=dict(target, indicator="CPI"), candidates=candidates), row)

    def test_duplicate_different_value_and_superseded_update_reference_rejected(self):
        target = dict(next(iter(self.current.values())), original_institution="BEA",
                      indicator="GDP", reference_period="2025Q1", unit="%", basis="annualized",
                      geography="US", qualifier=None, value="0.2", publication_date="2025-05-29")
        old = dict(target, value="0.3", publication_date="2025-04-30")
        row = dict(relation="duplicate", related_ids=["C1"], increment="", reason="same")
        candidates = {"C1": ("old", old)}
        args = dict(target=target, candidates=candidates, entries={}, origins={})
        with self.assertRaisesRegex(ValueError, "different comparable numeric value"):
            increments.decision(row, candidates, True, **args)
        rounded = dict(target, value="0.21")
        self.assertFalse(increments.different_printed_values(rounded, target))
        self.assertTrue(increments.different_printed_values(old, target))
        newer = dict(target, value="0.5", publication_date="2025-06-26")
        later = dict(target, reference_period="2025Q2", value="3.0", publication_date="2025-07-30")
        candidates["C2"] = ("old", newer)
        update = dict(row, relation="update", increment="new observation")
        with self.assertRaisesRegex(ValueError, "latest estimate.*C2"):
            increments.decision(update, candidates, True, **dict(args, target=later))
        self.assertEqual(increments.decision(dict(update, related_ids=["C2"]), candidates, True,
                                            **dict(args, target=later))["relation"], "update")

    def test_numeric_assertion_is_not_a_duplicate_or_correction_of_metadata(self):
        target = dict(next(iter(self.current.values())), value="0.3",
                      summary="GDP decreased 0.3%", quote="GDP decreased 0.3%")
        metadata = dict(target, value=None, summary="Release date: April 30",
                        quote="Date: 2025-04-30")
        duplicate = dict(relation="duplicate", related_ids=["C1"], increment="", reason="Same source")
        for first, second in ((target, metadata), (metadata, target)):
            candidates = {"C1": ("old", second)}
            with self.assertRaisesRegex(ValueError, "equivalent numeric content"):
                increments.decision(duplicate, candidates, True, target=first,
                                    candidates=candidates, entries={}, origins={})
        candidates = {"C1": ("old", metadata)}
        with self.assertRaisesRegex(ValueError, "earlier numeric estimate"):
            increments.decision(dict(duplicate, relation="correction", increment="Revised GDP"),
                                candidates, True, target=target, candidates=candidates, entries={}, origins={})

    def test_basis_semantics_are_not_programmatically_judged(self):
        atom = dict(next(iter(self.current.values())), basis="quarterly annualized rate")
        previous = dict(atom, basis="quarterly annualized rate")
        args = dict(target=atom, candidates={"b:x": ("old", previous)}, entries={}, origins={})
        row = dict(relation="duplicate", related_ids=["b:x"], increment="", reason="同一季度年化降幅")
        self.assertEqual(increments.decision(row, {"b:x"}, True, **args), row)
        self.assertEqual(increments.decision(dict(row, reason="同一季度同比降幅"),
                                             {"b:x"}, True, **args)["relation"], "duplicate")
        actual_yoy = dict(atom, basis="year-on-year")
        self.assertEqual(increments.decision(dict(row, reason="比较同比与年化"), {"b:x"}, True,
                                             **dict(args, target=actual_yoy))["relation"], "duplicate")

    def test_same_origin_cannot_be_independent(self):
        target = next(iter(self.current.values()))
        candidate = dict(target, source_hash="sha256:"+"1"*64)
        row = dict(relation="corroboration", related_ids=["b:x"], increment="Extra evidence", reason="Different copy")
        with self.assertRaisesRegex(ValueError, "independent"):
            increments.decision(row, {"b:x"}, True, target=target, candidates={"b:x":("old", candidate)}, entries={}, origins={})

    def test_corroboration_needs_anchored_independent_basis(self):
        target = dict(next(iter(self.current.values())), quote="Independently collected household survey evidence.")
        candidate = dict(target, source="sources/independent.txt", source_hash="sha256:"+"2"*64)
        row = dict(relation="corroboration", related_ids=["b:x"], increment="Independent survey",
                   reason="Another publisher")
        args = dict(target=target, candidates={"b:x":("old", candidate)}, entries={}, origins={})
        with self.assertRaisesRegex(ValueError, "exact source words"):
            increments.decision(row, {"b:x"}, True, **args)
        valid = dict(row, reason='Source states "Independently collected household survey evidence."')
        self.assertEqual(increments.decision(valid, {"b:x"}, True, **args), valid)
        for quotation in ("Downwardly revised 0.5% annualized rate",
                          "Independently reported the same statistic",
                          "The data were not independently collected"):
            with self.subTest(quotation=quotation), self.assertRaisesRegex(ValueError, "independent collection"):
                increments.decision(dict(row, reason=f'Source states "{quotation}"'), {"b:x"}, True,
                                    **dict(args, target=dict(target, quote=quotation)))
        release = dict(target, summary="Same GDP release", original_institution="BEA",
                       publication_date="2025-06-26", reference_period="2025Q1",
                       indicator="GDP growth", value="0.5", unit="%", basis="annualized")
        copy = dict(release, source="sources/reprint.txt", source_hash="sha256:"+"3"*64)
        with self.assertRaisesRegex(ValueError, "same release"):
            increments.decision(valid, {"b:x"}, True, target=release,
                                candidates={"b:x":("old", copy)}, entries={}, origins={})

    def test_exact_copied_body_is_duplicate_not_corroboration(self):
        a = next(iter(self.current.values()))
        b = dict(a, source="sources/copy.txt", source_id="Dcopy", source_hash="sha256:"+"3"*64)
        entries = {a["source_id"]: {"versions": {a["source_hash"]: {"body_hash": "same"}}},
                   b["source_id"]: {"versions": {b["source_hash"]: {"body_hash": "same"}}}}
        self.assertTrue(increments.same_body(entries, a, b))
        self.assertEqual(increments.comparable_signature(a), increments.comparable_signature(b))
        self.assertFalse(increments.same_origin(a, b, {}))

    def test_partial_scope_cannot_publish_unproven_novelty(self):
        atom = next(iter(self.current.values()))
        prior = dict(next(iter(self.old.values())), summary="Different earlier claim",
                     indicator="other indicator")
        rows = [(atom["id"], atom, {"prior": ("old", prior)}, 100, None, "partial")]
        calls = []
        def model(_, payload):
            calls.append(payload)
            self.assertFalse(payload["targets"]["T1"]["complete"])
            return {"T1": dict(relation="new", related_ids=[],
                                            increment="", reason="No matching claim in supplied candidates")}
        decisions, metrics = increments.compare_candidates(rows, model, related_candidates, {}, {},
                                                           self.root / "partial-test")
        row = decisions[atom["id"]]
        self.assertEqual((row["relation"], row["increment"], row["coverage"]), ("pending", "", "partial"))
        self.assertIn("候选范围不完整", row["reason"])
        self.assertEqual(metrics["model_calls"], 1)
        self.assertEqual(len(calls), 1)

    def test_rank_aliases_and_no_hard_filter(self):
        rows = {"a":{"summary":"Oil output in United Arab Emirates","subjects":["UAE"]},
                "b":{"summary":"Weather in Canada","subjects":["Canada"]}}
        self.assertEqual(related_candidates({"summary":"阿联酋石油", "subjects":["阿联酋"]}, rows), ["a","b"])

    def test_downstream_and_history_across_unchanged_catalog(self):
        model = lambda _,p: {eid: dict(relation="pending", related_ids=[], increment="", reason="Unclear") for eid in p["targets"]}
        first = increments.assess(self.root, "old-catalog", "new-catalog", model, related_candidates)
        retrieval(self.root, "unchanged")
        second = increments.assess(self.root, "new-catalog", "unchanged-catalog",
                                   lambda *_: self.fail("unchanged catalog must not call AI"), related_candidates)
        self.assertEqual(second["decisions"], {})
        self.assertEqual(increments.context(self.root, "unchanged", self.current)["decisions"], first["decisions"])
        document.prepare(self.root, "unchanged", "s", dict(objective="Oil", language="en",
                               scope_confirmation="Confirmed", methods=["thematic"]))
        analyze.prepare(self.root, "unchanged", None, "a", dict(objective="Oil", language="en",
                            scope_confirmation="Confirmed"))
        synth = common.load_record(self.root/"output/.synthesize-s/request.json")
        request, research, evidence = analyze.context(self.root, "a")
        self.assertEqual(synth["increments"], request["increments"])
        self.assertEqual(analysis_mod.analysis_payload(self.root, request, research, evidence)["increments"], request["increments"])
        self.assertEqual(information.verification_context(self.root, evidence), {})
        self.assertEqual(increments.restrict_context(request["increments"], {}), {})

    def test_tampered_record_and_wrong_baseline(self):
        model = lambda _,p: {eid: dict(relation="pending", related_ids=[], increment="", reason="Unclear") for eid in p["targets"]}
        result = increments.assess(self.root, "old-catalog", "new-catalog", model, related_candidates)
        path = increments.path_for(self.root, "new-catalog")
        result["base_hash"] = "wrong"
        common.save_record(path, result, overwrite=True)
        with self.assertRaisesRegex(ValueError, "version"):
            increments.read_assessment(self.root, "new-catalog")
