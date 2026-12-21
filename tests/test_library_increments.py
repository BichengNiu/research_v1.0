"""Global comparison reuses the existing semantic decision contract."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import sys
import unittest
from unittest.mock import patch

from research_app import host, library_increments, storage


class IncrementCommand(unittest.TestCase):
    def test_retired_history_command_is_rejected(self):
        with TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "research_app.library_increments",
                 str(Path(tmp) / "research.db")],
                capture_output=True, encoding="utf-8",
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("未知命令", result.stderr)
        self.assertEqual(result.stdout, "")


class SharedIncrements(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = storage.open_library(self.root / "research.db")
        self.addCleanup(self.db.close)

    def atom(self, key, summary, *, body=None, period="2026", value="6.5"):
        path = "sources/" + key + ".txt"
        digest = "sha256:" + key
        atom = dict(id="E" + key, claim_id="C" + key, source_id="D" + key, source=path,
                    source_hash=digest, summary=summary, quote=summary, subjects=["石油经济"],
                    indicator="石油GDP增速", reference_period=period, value=value,
                    geography="阿联酋", original_institution="机构A")
        return atom, {"body_hash": body or key}

    def add(self, atom, metadata):
        storage.add_source(self.db, atom["source_id"], atom["source_hash"], atom["source"],
                           metadata)
        return storage.put_atom(self.db, atom["source_hash"], atom)

    def assess(self, atom, metadata, generate):
        entries = {atom["source_id"]: {"versions": {atom["source_hash"]: metadata}}}
        return library_increments.assess(self.db, {atom["id"]: atom}, entries, generate,
                                         self.root / "checkpoint")

    def test_recalled_duplicates_decode_only_once(self):
        first, meta = self.atom("one", "石油GDP增速")
        second, second_meta = self.atom("two", "石油出口")
        rows = [(a["id"], storage.encode(a), storage.encode(m))
                for a, m in ((first, meta), (second, second_meta))]
        with patch.object(library_increments.json, "loads", wraps=library_increments.json.loads) as decode:
            result = library_increments.candidate_rows([rows[0], rows[1], rows[0]])
        self.assertEqual(list(result), [first["id"], second["id"]])
        self.assertEqual(result, {first["id"]: (first, meta), second["id"]: (second, second_meta)})
        self.assertEqual(decode.call_count, 4)

    def test_exact_body_duplicate_requires_no_model(self):
        first, meta = self.atom("one", "石油GDP预计增长6.5%", body="same")
        with storage.transaction(self.db):
            old = self.add(first, meta)
        second, meta = self.atom("two", first["summary"], body="same")
        def no_model(*args):
            raise AssertionError("exact body duplicate called AI")
        decisions, metrics = self.assess(second, meta, no_model)
        row, = decisions.values()
        self.assertEqual(row["relation"], "duplicate")
        self.assertEqual(row["related_ids"][0]["version_hash"], old)
        self.assertEqual(metrics["model_calls"], 0)
        with storage.transaction(self.db):
            self.add(second, meta)
            library_increments.save(self.db, decisions)
        snapshot = storage.backup_library(self.db, self.root / "restored.db")
        with closing(storage.open_library(snapshot)) as restored:
            self.assertEqual(restored.execute("SELECT * FROM increments").fetchall(),
                             self.db.execute("SELECT * FROM increments").fetchall())

    def test_update_uses_earlier_version(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        first.update(unit="%", basis="annualized")
        with storage.transaction(self.db):
            old = self.add(first, meta)
        second, meta = self.atom("two", "2027年石油GDP增速7.2%", period="2027", value="7.2")
        second.update(unit="%", basis="annualized")
        def generate(prompt, payload):
            eid, target = next(iter(payload["targets"].items()))
            self.assertTrue(target["complete"])
            self.assertEqual(eid, "T1")
            self.assertEqual(list(target["candidates"]), ["C1"])
            self.assertNotIn(old, target["candidates"])
            self.assertEqual(payload["candidate_pool"]["C1"]["summary"], first["summary"])
            return {eid: {"relation": "later_observation_or_event", "related_ids": ["C1"],
                                       "increment": "新增2027年观测", "reason": "期间更新"}}
        decisions, metrics = self.assess(second, meta, generate)
        row = next(iter(decisions.values()))
        self.assertEqual(row["relation"], "update")
        self.assertEqual(row["related_ids"], [{"version_hash": old, "evidence_id": first["id"]}])
        self.assertEqual(row["increment"], second["summary"])
        self.assertEqual(metrics["model_calls"], 1)

    def test_revision_uses_anchored_publication_context_and_numeric_peers(self):
        first, meta = self.atom("advance", "GDP decreased 0.3%", period="2025Q1", value="0.3")
        first["value_literal"] = "0.3%"
        title = "GDP advance estimate"
        meta["bibliography"] = {"title": dict(value=title, quote="Title: " + title, status="原件提取")}
        metadata, metadata_fields = self.atom("header", title, value=None)
        with storage.transaction(self.db):
            old = self.add(first, meta)
            self.add(metadata, metadata_fields)
        second, second_meta = self.atom("second", "GDP decreased 0.2%", period="2025Q1", value="0.2")
        second["value_literal"] = "0.2%"
        second_title = "GDP second estimate"
        second_meta["bibliography"] = {
            "title": dict(value=second_title, quote="Title: " + second_title, status="原件提取"),
            "publisher": dict(value="Unanchored", quote="Other text", status="原件提取"),
        }

        def generate(prompt, payload):
            target = payload["targets"]["T1"]
            self.assertEqual(target["atom"]["source_context"], {
                "title": {"value": second_title, "quote": "Title: " + second_title}})
            peer, = target["equivalence_candidates"]
            prior = payload["candidate_pool"][peer]
            self.assertEqual(prior["source_context"]["title"]["value"], title)
            self.assertEqual(prior["value"], "0.3")
            self.assertEqual(len(target["candidates"]), 2)
            # A wrong model-stated direction must not reach downstream context.
            return {"T1": dict(relation="revises_same_observation", related_ids=[peer],
                                             increment="0.3% to 0.2%", reason="第二次预估下修至下降0.2%")}

        results, metrics = self.assess(second, second_meta, generate)
        result, = results.values()
        self.assertEqual(result["relation"], "correction")
        self.assertEqual(result["related_ids"][0]["version_hash"], old)
        self.assertEqual(result["increment"], "此前：" + first["summary"] + "；本次：" + second["summary"]
                         + "；程序计算：由 -0.3 修订为 -0.2（上修 0.1）")
        self.assertNotIn("下修", result["reason"])
        self.assertEqual(metrics["model_calls"], 1)

    def test_revision_direction_is_computed_only_when_the_sign_is_unambiguous(self):
        note = library_increments.increments.revision_note
        def row(quote, literal, value="0.2"):
            return dict(quote=quote, value_literal=literal, value=value, unit="%")
        self.assertEqual(note(row("GDP增长0.3%", "0.3%", "0.3"), row("GDP增长0.5%", "0.5%", "0.5")),
                         "程序计算：由 0.3 修订为 0.5（上修 0.2）")
        self.assertEqual(note(row("降幅为0.3%", "0.3%", "0.3"), row("下降0.5%", "0.5%", "0.5")),
                         "程序计算：由 -0.3 修订为 -0.5（下修 0.2）")
        self.assertEqual(note(row("rose 3% and fell 0.2%", "0.2%"), row("fell 0.2%", "0.2%")),
                         "程序计算：-0.2 修订为 -0.2，数值未变")
        unclear = "程序未能确定修订方向，以前后原文为准"
        self.assertEqual(note(row("0.2% then 0.2%", "0.2%"), row("fell 0.1%", "0.1%", "0.1")), unclear)
        self.assertEqual(note(row("增长转为下降0.2%", "0.2%"), row("下降0.1%", "0.1%", "0.1")), unclear)
        self.assertEqual(note(row("fell 1-2%", "1-2%", "1-2"), row("fell 0.1%", "0.1%", "0.1")), unclear)

    def test_latest_prior_reference_is_resolved_without_another_model_call(self):
        first, meta = self.atom("first", "GDP decreased 0.3%", period="2025Q1", value="0.3")
        latest, latest_meta = self.atom("latest", "GDP decreased 0.5%", period="2025Q1", value="0.5")
        target, target_meta = self.atom("next", "GDP increased 3.0%", period="2025Q2", value="3.0")
        for row, day in zip((first, latest, target), ("2025-04-30", "2025-06-26", "2025-07-30")):
            row.update(original_institution="BEA", basis="annualized", unit="%", publication_date=day)
        with storage.transaction(self.db):
            self.add(first, meta)
            expected = self.add(latest, latest_meta)
        def generate(_, payload):
            row = payload["targets"]["T1"]
            stale = next(k for k in row["candidates"] if payload["candidate_pool"][k]["value"] == "0.3")
            return {"T1": dict(relation="later_observation_or_event", related_ids=[stale],
                                             increment="Previous 0.3%", reason="New period")}
        decisions, metrics = self.assess(target, target_meta, generate)
        result, = decisions.values()
        self.assertEqual(result["relation"], "update")
        self.assertEqual(result["related_ids"][0]["version_hash"], expected)
        self.assertEqual(result["increment"], target["summary"])
        self.assertEqual(metrics["model_calls"], 1)

    def test_invalid_alias_rejected_and_precise_feedback_repairs(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        with storage.transaction(self.db):
            old = self.add(first, meta)
        second, meta = self.atom("two", "2027年石油GDP增速7.2%", period="2027", value="7.2")
        feedback = []
        def generate(prompt, payload):
            feedback.append(payload["validation_feedback"])
            reference = "C999" if len(feedback) == 1 else "C1"
            return {"T1": dict(relation="later_observation_or_event", related_ids=[reference],
                                            increment="新增2027年观测", reason="期间更新")}
        decisions, metrics = self.assess(second, meta, generate)
        self.assertEqual(feedback[0], "")
        self.assertIn("T1: related_ids contains IDs outside", feedback[1])
        self.assertIn("allowed: C1", feedback[1])
        self.assertEqual(next(iter(decisions.values()))["related_ids"][0]["version_hash"], old)
        self.assertEqual(metrics["model_calls"], 2)

    def test_first_document_does_not_compare_its_own_claims_with_ai(self):
        first, meta = self.atom("first", "石油GDP增速0%")
        atoms = {}
        for i in range(545):
            row = dict(first, id=f"E{i:024x}", claim_id=f"C{i:024x}",
                       summary=f"石油GDP增速{i}%", quote=f"石油GDP增速{i}%", value=str(i))
            atoms[row["id"]] = row
        repeated = dict(atoms[f"E{0:024x}"], id="Ezz", claim_id="Czz")
        atoms[repeated["id"]] = repeated
        entries = {first["source_id"]: {"versions": {first["source_hash"]: meta}}}
        results, metrics = library_increments.assess(self.db, atoms, entries,
            lambda *_: self.fail("a single document must not trigger cross-document comparison"),
            self.root / "checkpoint")
        self.assertEqual(metrics["model_calls"], 0)
        self.assertEqual(len(results), 546)
        self.assertEqual(metrics["counts"], {"new": 545, "duplicate": 1})
        duplicate = results[storage.atom_version(repeated["source_hash"], repeated)]
        self.assertEqual(duplicate["related_ids"][0]["evidence_id"], f"E{0:024x}")
        self.assertEqual((duplicate["compared"], duplicate["eligible"]), (1, 1))

    def test_same_source_corroboration_cannot_be_asserted(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        with storage.transaction(self.db):
            self.add(first, meta)
        second, second_meta = self.atom("two", "另一条同源观测")
        second.update(source=first["source"], source_id=first["source_id"])
        def generate(_, payload):
            target = payload["targets"]["T1"]
            self.assertEqual(target["independent_candidates"], [])
            self.assertEqual(target["candidates"], ["C1"])
            return {"T1": dict(relation="corroboration", related_ids=["C1"],
                               increment="独立佐证", reason="同源材料")}
        decisions, metrics = self.assess(second, second_meta, generate)
        row, = decisions.values()
        self.assertEqual((row["relation"], row["increment"]), ("pending", ""))
        self.assertIn("不能确认独立佐证", row["reason"])
        self.assertEqual(metrics["model_calls"], 1)

    def test_same_release_repeated_report_is_not_another_revision(self):
        older, meta = self.atom("old", "BEA advance estimate: GDP decreased 0.2%", period="2025Q1", value="0.2")
        current, current_meta = self.atom("current", "BEA third estimate: GDP decreased 0.5%", period="2025Q1", value="0.5")
        for row in (older, current):
            row.update(original_institution="BEA", basis="annualized rate", unit="%",
                       publication_date="2025-05-29" if row is older else "2025-06-26")
        with storage.transaction(self.db):
            self.add(older, meta)
            known = self.add(current, current_meta)
        copy, copy_meta = self.atom("reprint", current["summary"], period="2025Q1", value="0.5")
        copy.update(original_institution="BEA", publication_date="2025-06-26",
                    basis="annualized rate", unit="%", attribution="Media reports BEA third estimate")
        decisions, metrics = self.assess(copy, copy_meta, lambda *_: self.fail("exact release duplicate called AI"))
        result, = decisions.values()
        self.assertEqual(result["relation"], "duplicate")
        self.assertEqual(result["related_ids"][0]["version_hash"], known)
        self.assertEqual(metrics["model_calls"], 0)
        self.assertEqual(result["method"], "exact")
        self.assertFalse(library_increments.increments.same_statement(copy, dict(current, original_institution="Other")))
        self.assertFalse(library_increments.increments.same_statement(copy, dict(current, publication_date="2025-06-27")))

    def test_cross_target_reference_repairs_only_invalid_target(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        with storage.transaction(self.db):
            old = self.add(first, meta)
        second, second_meta = self.atom("two", "2027年石油GDP增速7.2%", period="2027", value="7.2")
        third, third_meta = self.atom("three", "2028年石油GDP增速7.8%", period="2028", value="7.8")
        second["publication_date"] = "2027-01-01"
        third["publication_date"] = "2028-01-01"
        atoms = {a["id"]: a for a in (second, third)}
        entries = {a["source_id"]: {"versions": {a["source_hash"]: m}}
                   for a, m in ((second, second_meta), (third, third_meta))}
        calls = []
        def generate(prompt, payload):
            calls.append(payload)
            if len(calls) == 1:
                first_target, second_target = payload["targets"].values()
                refs = [pid for target in (first_target, second_target) for pid in target["candidates"]]
                self.assertEqual(len(refs), 3)
                self.assertEqual(len(payload["candidate_pool"]), 2)
                self.assertEqual(set(refs), set(payload["candidate_pool"]))
                self.assertEqual(sum(atom["summary"] == first["summary"]
                                     for atom in payload["candidate_pool"].values()), 1)
                foreign, = set(second_target["candidates"]) - set(first_target["candidates"])
                valid = next(iter(second_target["candidates"]))
                return {
                    "T1": dict(relation="later_observation_or_event", related_ids=[foreign], increment="新增观测", reason="期间更新"),
                    "T2": dict(relation="later_observation_or_event", related_ids=[valid], increment="新增观测", reason="期间更新")}
            self.assertEqual(list(payload["targets"]), ["T1"])
            self.assertEqual(list(payload["targets"]["T1"]["candidates"]), ["C1"])
            self.assertEqual(len(payload["candidate_pool"]), 1)
            self.assertIn("T1: related_ids contains IDs outside", payload["validation_feedback"])
            return {"T1": dict(relation="later_observation_or_event", related_ids=["C1"],
                                            increment="新增观测", reason="期间更新")}
        decisions, metrics = library_increments.assess(self.db, atoms, entries, generate, self.root / "checkpoint")
        self.assertEqual(metrics["model_calls"], 2)
        self.assertEqual(len(decisions), 2)
        self.assertEqual(decisions[storage.atom_version(second["source_hash"], second)]["related_ids"][0]["version_hash"], old)
        replay, metrics = library_increments.assess(self.db, atoms, entries,
            lambda *_: self.fail("validated checkpoint should be reused"), self.root / "checkpoint")
        self.assertEqual(replay, decisions)
        self.assertEqual((metrics["model_calls"], metrics["input_bytes"], metrics["output_bytes"]), (0, 0, 0))

    def test_partial_checkpoint_survives_failure_and_binds_execution(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        with storage.transaction(self.db):
            self.add(first, meta)
        second, meta2 = self.atom("two", "2027年石油GDP增速7.2%", period="2027", value="7.2")
        third, meta3 = self.atom("three", "2028年石油GDP增速7.8%", period="2028", value="7.8")
        second["publication_date"], third["publication_date"] = "2027-01-01", "2028-01-01"
        atoms = {a["id"]: a for a in (second, third)}
        entries = {a["source_id"]: {"versions": {a["source_hash"]: m}}
                   for a, m in ((second, meta2), (third, meta3))}
        valid = dict(relation="later_observation_or_event", related_ids=["C1"], increment="新增观测", reason="期间更新")
        seen = []
        def fail_one(_, payload):
            seen.append(list(payload["targets"]))
            return {alias: dict(valid, related_ids=["C999"]) if alias == "T1" else valid
                                  for alias in payload["targets"]}
        checkpoint = self.root / "checkpoint"
        with self.assertRaisesRegex(ValueError, "T1: related_ids"):
            library_increments.assess(self.db, atoms, entries, fail_one, checkpoint)
        self.assertEqual(seen, [["T1", "T2"], ["T1"]])
        self.assertEqual(len(list(checkpoint.glob("*.json"))), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM increments").fetchone()[0], 0)
        seen.clear()
        def repair(_, payload):
            seen.append(list(payload["targets"]))
            return {alias: valid for alias in payload["targets"]}
        result, metrics = library_increments.assess(self.db, atoms, entries, repair, checkpoint)
        self.assertEqual(seen, [["T1"]])
        self.assertEqual(len(result), 2)
        self.assertEqual(metrics["model_calls"], 1)
        seen.clear()
        repair.execution_identity = "changed-model"
        library_increments.assess(self.db, atoms, entries, repair, checkpoint)
        self.assertEqual(seen, [["T1", "T2"]])

    def test_isolated_repair_uses_actual_top_level_target_id(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        with storage.transaction(self.db):
            self.add(first, meta)
        second, meta = self.atom("two", "2027年石油GDP增速7.2%", period="2027", value="7.2")
        calls = []
        def generate(prompt, payload):
            calls.append(payload)
            self.assertIn('Return {"T1":', prompt)
            row = dict(relation="later_observation_or_event", related_ids=["C1"], increment="新增观测", reason="期间更新")
            if len(calls) == 1:
                return {"T1": dict(row, related_ids=["C999"])}
            self.assertEqual(list(payload["targets"]["T1"]["candidates"]), ["C1"])
            return {"T1": row}
        result, metrics = self.assess(second, meta, generate)
        self.assertEqual(next(iter(result.values()))["relation"], "update")
        self.assertEqual(metrics["model_calls"], 2)
        self.assertEqual(len(calls), 2)

    def test_invalid_json_uses_one_isolated_repair_and_counts_request(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        with storage.transaction(self.db):
            self.add(first, meta)
        second, meta = self.atom("two", "2027年石油GDP增速7.2%", period="2027", value="7.2")
        calls = []
        def generate(prompt, payload):
            calls.append(payload)
            if len(calls) == 1:
                raise host.InvalidModelOutput("malformed JSON")
            self.assertIn("malformed JSON", payload["validation_feedback"])
            return {"T1": dict(relation="later_observation_or_event", related_ids=["C1"],
                increment="2027年新增观测7.2%", reason="期间更新")}
        result, metrics = self.assess(second, meta, generate)
        self.assertEqual(next(iter(result.values()))["relation"], "update")
        self.assertEqual(metrics["model_calls"], 2)
        self.assertEqual(len(calls), 2)

    def test_transport_error_stops_without_semantic_retry(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        with storage.transaction(self.db):
            self.add(first, meta)
        second, meta = self.atom("two", "2027年石油GDP增速7.2%", period="2027", value="7.2")
        calls = []
        def generate(prompt, payload):
            calls.append(payload)
            if len(calls) == 1:
                raise host.InvalidModelOutput("malformed JSON")
            raise host.ModelTransportError("provider unavailable")
        with self.assertRaisesRegex(host.ModelTransportError, "provider unavailable"):
            self.assess(second, meta, generate)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM increments").fetchone()[0], 0)

    def test_new_increment_is_derived_from_the_accepted_target(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        with storage.transaction(self.db):
            self.add(first, meta)
        second, meta = self.atom("two", "独立的新信息")
        def generate(prompt, payload):
            return {"T1": dict(relation="new", related_ids=[],
                                             increment="", reason="独立事项")}
        decisions, metrics = self.assess(second, meta, generate)
        row, = decisions.values()
        self.assertEqual(row["relation"], "new")
        self.assertEqual(row["increment"], second["summary"])
        self.assertEqual(metrics["model_calls"], 1)

    def test_repair_receives_invalid_increment_and_must_fill_it(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        with storage.transaction(self.db):
            old = self.add(first, meta)
        second, meta = self.atom("two", "2027年石油GDP增速7.2%", period="2027", value="7.2")
        calls = []
        invalid = dict(relation="later_observation_or_event", related_ids=["C1"], increment="", reason="期间更新")
        def generate(prompt, payload):
            calls.append(payload)
            self.assertIn("increment MUST", prompt)
            if len(calls) == 1:
                return {"T1": invalid}
            self.assertIn("missing substantive increment", payload["validation_feedback"])
            self.assertEqual(payload["rejected_response"], invalid)
            return {"T1": dict(invalid, increment="新增2027年观测7.2%")}
        decisions, metrics = self.assess(second, meta, generate)
        row, = decisions.values()
        self.assertEqual(metrics["model_calls"], 2)
        self.assertEqual(row["increment"], "新增2027年观测7.2%")
        self.assertEqual(row["related_ids"][0]["version_hash"], old)

    def test_invalid_alias_never_persists(self):
        first, meta = self.atom("one", "2026年石油GDP增速6.5%")
        with storage.transaction(self.db):
            self.add(first, meta)
        second, meta = self.atom("two", "2027年石油GDP增速7.2%", period="2027", value="7.2")
        def generate(prompt, payload):
            return {"T1": dict(relation="later_observation_or_event", related_ids=["C999"],
                                            increment="新增2027年观测", reason="期间更新")}
        with self.assertRaisesRegex(ValueError, "T1: related_ids"):
            self.assess(second, meta, generate)
        self.assertEqual(self.db.execute("SELECT count(*) FROM increments").fetchone()[0], 0)
        self.assertFalse(list((self.root / "checkpoint").glob("*.json")))

    def test_large_corpus_does_not_claim_complete_coverage(self):
        with storage.transaction(self.db):
            for i in range(library_increments.POOL + 20):
                atom, meta = self.atom(str(i), "其他无关报道")
                atom.update(subjects=["其他"], indicator="其他", geography="其他", original_institution="其他")
                self.add(atom, meta)
        target, meta = self.atom("target", "石油GDP预计增长6.5%")
        target.update(indicator=None, subjects=[])
        def generate(prompt, payload):
            return {eid: {"relation": "pending", "related_ids": [], "increment": "",
                                         "reason": "候选覆盖不足"}
                                  for eid in payload["targets"]}
        decisions, _ = self.assess(target, meta, generate)
        row, = decisions.values()
        self.assertEqual(row["relation"], "pending")
        self.assertLess(row["compared"], row["eligible"])


    def test_scoped_novelty_and_related_recall_at_scale(self):
        from time import monotonic
        prior = 0
        for size in (100,1000,10000):
            with storage.transaction(self.db):
                for i in range(prior,size):
                    atom,meta = self.atom("unrelated"+str(i),"其他无关天气报道")
                    atom.update(subjects=["气象"],indicator="降雨",geography="加拿大",original_institution="其他")
                    self.add(atom,meta)
            prior = size
            target,meta = self.atom("target","石油GDP预计增长6.5%")
            start = monotonic()
            decisions,_ = self.assess(target,meta,lambda *_: self.fail("no retrieved candidates"))
            row, = decisions.values()
            self.assertEqual(row["relation"],"new")
            self.assertEqual(row["coverage"],"retrieved")
            self.assertEqual(row["eligible"],size)
            self.assertEqual(row["compared"],0)
            self.assertIn("未穷尽全库语义",row["reason"])
            print("SCOPED_RECALL_PROFILE",size,round((monotonic()-start)*1000,2))
        first,meta = self.atom("matching","2025年石油GDP增速5.0%",period="2025",value="5.0")
        with storage.transaction(self.db):
            old = self.add(first,meta)
        target,meta = self.atom("target","2026年石油GDP增速6.5%")
        def generate(prompt,payload):
            key, target = next(iter(payload["targets"].items()))
            self.assertTrue(target["complete"])
            self.assertEqual(target["coverage"],"retrieved")
            self.assertEqual(len(target["candidates"]),1)
            return {key:dict(relation="later_observation_or_event",related_ids=list(target["candidates"]),
                                          increment="新增2026年观测",reason="时期更新")}
        decisions,_ = self.assess(target,meta,generate)
        row, = decisions.values()
        self.assertEqual(row["related_ids"][0]["version_hash"],old)
        self.assertEqual(row["coverage"],"retrieved")

    def test_truncated_recall_never_claims_scope_complete(self):
        with storage.transaction(self.db):
            for i in range(library_increments.POOL+1):
                atom,meta = self.atom(str(i),"石油GDP增速")
                self.add(atom,meta)
        target,meta = self.atom("target","石油GDP预计增长6.5%")
        def generate(prompt,payload):
            key,target = next(iter(payload["targets"].items()))
            self.assertFalse(target["complete"])
            self.assertEqual(target["coverage"],"partial")
            return {key:dict(relation="pending",related_ids=[],increment="",reason="候选过多")}
        decisions,_ = self.assess(target,meta,generate)
        row, = decisions.values()
        self.assertEqual(row["relation"],"pending")
        self.assertEqual(row["coverage"],"partial")

    def test_57_library_candidates_allow_new_with_complete_coverage(self):
        with storage.transaction(self.db):
            for i in range(57):
                atom, meta = self.atom(str(i), f"先前信息 {i}", period=str(1900 + i))
                self.add(atom, meta)
        target, meta = self.atom("target", "不同的新信息", period="2100")
        def generate(_, payload):
            row = payload["targets"]["T1"]
            self.assertEqual(len(row["candidates"]), 57)
            self.assertEqual(row["coverage"], "all")
            return {"T1": dict(relation="new", related_ids=[], increment="", reason="独立信息")}
        decisions, _ = self.assess(target, meta, generate)
        row, = decisions.values()
        self.assertEqual((row["relation"], row["coverage"], row["compared"]), ("new", "all", 57))

    def test_byte_limit_keeps_highest_ranked_and_downgrades_new(self):
        from research_app import search
        with storage.transaction(self.db):
            for i in range(40):
                atom, meta = self.atom(str(i), f"先前信息 {i}" + "说明" * 300, period=str(1900 + i))
                self.add(atom, meta)
        target, meta = self.atom("target", "不同的新信息", period="2100")
        originals = library_increments.candidate_rows(self.db.execute(library_increments.PROJECTION + " ORDER BY a.claim_id"))
        ordered = search.related_candidates(target, {k: a for k, (a, _) in originals.items()})
        def generate(_, payload):
            row = payload["targets"]["T1"]
            actual = [payload["candidate_pool"][c]["summary"] for c in row["candidates"]]
            self.assertGreater(len(actual), 0)
            self.assertLess(len(actual), len(ordered))
            self.assertEqual(actual, [originals[k][0]["summary"] for k in ordered[:len(actual)]])
            self.assertEqual(row["coverage"], "partial")
            return {"T1": dict(relation="new", related_ids=[], increment="", reason="独立信息")}
        with patch("research_core.increments.TARGET_BYTES", 8000):
            decisions, _ = self.assess(target, meta, generate)
        row, = decisions.values()
        self.assertEqual(row["relation"], "pending")
        self.assertTrue(row["reason"].startswith("候选范围不完整，不能确认全新信息："))

    def test_complete_recall_within_pool_is_retrieved(self):
        with storage.transaction(self.db):
            for i in range(100):
                atom, meta = self.atom(str(i), "无关天气消息", period=str(1900 + i))
                atom.update(subjects=["气象"], indicator="降雨", geography="加拿大", original_institution="其他")
                self.add(atom, meta)
            for i in range(10):
                atom, meta = self.atom("match" + str(i), "石油GDP增长", period=str(2000 + i))
                self.add(atom, meta)
        target, meta = self.atom("target", "石油GDP新情况", period="2100")
        def generate(_, payload):
            row = payload["targets"]["T1"]
            self.assertEqual(row["coverage"], "retrieved")
            self.assertEqual(len(row["candidates"]), 10)
            return {"T1": dict(relation="new", related_ids=[], increment="", reason="独立信息")}
        decisions, _ = self.assess(target, meta, generate)
        self.assertEqual(next(iter(decisions.values()))["coverage"], "retrieved")

    # Same-document duplicates are recognised from the asserted content, not model wording.
    def batch(self, *rows):
        atoms = {}
        for i, (key, summary, extra) in enumerate(rows):
            atom, _ = self.atom(key, summary)
            atom.update({"id": f"E{i}", "claim_id": f"C{i}", "quote": "石油GDP增速增长6.5%", "value_literal": "6.5%", "unit": "%", "basis": "同比",
                         "relation_anchors": [{"quote": "上下文" + str(i)}], **extra})
            atoms[atom["id"]] = atom
        return atoms

    def run_batch(self, atoms, calls=None):
        def generate(prompt, payload):
            if calls is not None:
                calls.append(payload)
            return {t: {"relation": "pending", "related_ids": [], "increment": "", "reason": "无同指标"}
                    for t in payload["targets"]}
        entries = {a["source_id"]: {"versions": {a["source_hash"]: {"body_hash": a["source_id"]}}}
                   for a in atoms.values()}
        return library_increments.assess(self.db, atoms, entries, generate, self.root / "checkpoint")

    def test_same_sentence_in_same_document_is_duplicate_despite_wording(self):
        atoms = self.batch(("doc", "石油GDP增速6.5%", {}), ("doc", "石油产出速度为六点五", {}))
        results, metrics = self.run_batch(atoms)
        (first, second) = [results[storage.atom_version(a["source_hash"], a)] for a in atoms.values()]
        self.assertEqual((first["relation"], second["relation"]), ("new", "duplicate"))
        self.assertEqual(second["related_ids"][0]["evidence_id"], "E0")
        self.assertEqual(metrics["model_calls"], 0)

    def test_same_sentence_in_different_documents_is_not_merged(self):
        atoms = self.batch(("a", "石油GDP增速6.5%", {}), ("b", "石油GDP增长六点五", {}))
        results, _ = self.run_batch(atoms)
        self.assertNotIn("duplicate", {row["relation"] for row in results.values()})

    def test_unknown_indicator_or_period_is_not_merged(self):
        for field, value in (("indicator", "unknown"), ("reference_period", "unknown")):
            atoms = self.batch(("doc", "石油GDP增速6.5%", {field: value}),
                               ("doc", "石油GDP增长六点五", {field: value}))
            results, _ = self.run_batch(atoms)
            self.assertNotIn("duplicate", {row["relation"] for row in results.values()}, field)

    def test_different_condition_is_not_merged(self):
        for field, value in (("value", "7.0"), ("unit", "万"), ("basis", "环比"),
                             ("qualifier", "预测"), ("reference_period", "2027")):
            atoms = self.batch(("doc", "石油GDP增速6.5%", {}), ("doc", "石油GDP增长六点五", {field: value}))
            results, _ = self.run_batch(atoms)
            self.assertNotIn("duplicate", {row["relation"] for row in results.values()}, field)

    def test_one_quotation_with_several_assertions_is_not_merged(self):
        cases = (
            # the literal occurs twice: its position in the quotation cannot be confirmed
            ("A行业增长3%", "B行业下降3%", {"quote": "A行业增长3%，B行业下降3%", "value": "3", "value_literal": "3%"}),
            # same number and quotation but the stated direction differs
            ("产值增长3%", "产值下降3%", {"quote": "产值3%", "value": "3", "value_literal": "3%"}),
        )
        for first, second, extra in cases:
            atoms = self.batch(("doc", first, extra), ("doc", second, extra))
            results, _ = self.run_batch(atoms)
            self.assertNotIn("duplicate", {row["relation"] for row in results.values()}, first)

    def test_same_literal_at_different_positions_is_not_merged(self):
        first = {"quote": "2025年增长3.5%，2026年预计增长3.5%", "value": "3.5", "value_literal": "3.5%"}
        atoms = self.batch(("doc", "石油GDP增速6.5%", first), ("doc", "石油GDP增长六点五", first))
        results, _ = self.run_batch(atoms)
        self.assertNotIn("duplicate", {row["relation"] for row in results.values()})

    def test_exact_signature_rule_still_applies_when_fields_unknown(self):
        atoms = self.batch(("doc", "石油GDP增速6.5%", {"indicator": "unknown"}),
                           ("doc", "石油GDP增速6.5%", {"indicator": "unknown"}))
        atoms["E1"]["relation_anchors"] = atoms["E0"]["relation_anchors"]
        results, _ = self.run_batch(atoms)
        self.assertEqual(sorted(r["relation"] for r in results.values()), ["duplicate", "new"])


if __name__ == "__main__":
    unittest.main()
