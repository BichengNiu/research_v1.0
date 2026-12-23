"""N2: request packing, background confirmation job, lock conflict and receipt recovery."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
import json
import unittest

from filelock import Timeout

from research_app import host, library_ingest, library_publish, storage
from research_app import jobs as jobs_mod
from research_app import projects as projects_mod
from research_core import increments
from test_library_ingest import mixed_intake, pause_mixed_intake
from test_synthesize import retrieval


def atom(name, *, size=0):
    text = f"指标{name}" + "说明" * size
    return dict(id=f"E{name}", summary=text, quote=text, source=f"sources/{name}.txt", source_id=f"D{name}",
                source_hash="sha256:" + name.encode().hex().ljust(64, "0"), subjects=["石油"])


def rows_for(targets, candidates_of):
    """Every target gets its own deterministic candidate set; scope is complete."""
    for t in targets:
        pool = candidates_of(t)
        yield t["id"], t, {k: ("old", v) for k, v in pool.items()}, len(pool), None, "all"


def rank(target, rows, *, cache=None):
    return list(rows)


def answer(prompt, payload):
    """One decision per target, derived only from that target's own atom and candidate list."""
    return {alias: dict(relation="supplement", related_ids=[row["candidates"][0]],
                        increment="补充" + row["atom"]["summary"], reason="独立判断")
            for alias, row in payload["targets"].items()}


class Packing(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.priors = {f"p{i}": atom(f"prior{i}", size=40) for i in range(30)}
        self.targets = [atom(f"t{i:02}", size=10) for i in range(24)]

    def shared(self, target):
        return self.priors

    def run_compare(self, name, model, candidates_of=None, **options):
        return increments.compare_candidates(rows_for(self.targets, candidates_of or self.shared), model, rank,
                                             {}, {}, self.root / name, **options)

    def test_shared_candidates_pack_four_to_eight_targets_per_request(self):
        payloads = []
        def model(prompt, payload):
            payloads.append(payload)
            return answer(prompt, payload)
        _, metrics = self.run_compare("packed", model)
        sizes = [len(p["targets"]) for p in payloads]
        self.assertEqual(sizes, [8, 8, 8])
        self.assertEqual(metrics["model_calls"], 3)
        for payload in payloads:
            self.assertLessEqual(len(increments.canonical(payload)), increments.MAX_BYTES)
            self.assertEqual(set(payload["candidate_pool"]),
                             {c for row in payload["targets"].values() for c in row["candidates"]})

    def test_large_shared_pool_is_serialized_once_and_packs_eight(self):
        self.priors = {f"p{i}": atom(f"prior{i}", size=65) for i in range(57)}
        for n in (8, 9, 16, 19):
            with self.subTest(targets=n):
                self.targets = [atom(f"t{i:02}", size=10) for i in range(n)]
                payloads = []
                def model(prompt, payload):
                    payloads.append(payload)
                    return answer(prompt, payload)
                _, metrics = self.run_compare(f"pool-{n}", model)
                self.assertEqual(metrics["model_calls"], (n + 7) // 8)
                for payload in payloads:
                    self.assertLessEqual(len(increments.canonical(payload)), increments.MAX_BYTES)
                    self.assertEqual(len(payload["candidate_pool"]), 57)
                    self.assertTrue(all(len(t["candidates"]) == 57 and t["coverage"] == "all"
                                        for t in payload["targets"].values()))

    def test_distinct_large_candidates_split_by_serialized_size(self):
        """Distinct candidates sum in the request; a pack never exceeds the measured byte budget."""
        def own(target):
            return {f"{target['id']}-{i}": atom(f"{target['id']}c{i}", size=400) for i in range(24)}
        payloads = []
        def model(prompt, payload):
            payloads.append(payload)
            return answer(prompt, payload)
        _, metrics = self.run_compare("split", model, own)
        self.assertTrue(all(len(increments.canonical(p)) <= increments.MAX_BYTES for p in payloads))
        self.assertTrue(all(1 <= len(p["targets"]) <= increments.MAX_TARGETS for p in payloads))
        self.assertGreater(len(payloads), 3)
        self.assertEqual(sum(len(p["targets"]) for p in payloads), len(self.targets))

    def test_packed_and_single_target_replay_agree_row_by_row(self):
        packed, _ = self.run_compare("a", answer)
        with patch.object(increments, "MAX_TARGETS", 1):
            single, metrics = self.run_compare("b", answer)
        self.assertEqual(metrics["model_calls"], len(self.targets))
        self.assertEqual(packed.keys(), single.keys())
        for eid in packed:
            for field in ("relation", "related_ids", "increment", "reason", "compared", "eligible", "coverage"):
                self.assertEqual(packed[eid][field], single[eid][field], (eid, field))
            self.assertTrue(packed[eid]["related_ids"])

    def test_missing_targets_are_reviewed_alone_and_boundedly(self):
        calls = []
        def model(prompt, payload):
            calls.append(set(payload["targets"]))
            decided = answer(prompt, payload)
            if len(payload["targets"]) > 1:
                decided.pop("T3")
                decided.pop("T5")
            return decided
        results, metrics = self.run_compare("partial", model)
        self.assertEqual(len(results), len(self.targets))
        self.assertEqual(metrics["model_calls"], 3 + 2 * 3)
        self.assertEqual([c for c in calls if len(c) == 1], [{"T3"}, {"T5"}] * 3)

    def test_unparseable_pack_retries_once_before_individual_repairs(self):
        class Truncated(Exception):
            pass
        state = {"failures": 0}
        calls = []
        def model(prompt, payload):
            calls.append(payload)
            if len(payload["targets"]) > 1 and state["failures"] < 2:
                state["failures"] += 1
                raise Truncated("输出被截断")
            return answer(prompt, payload)
        results, metrics = self.run_compare("trunc", model, invalid_output=(Truncated,))
        self.assertEqual(len(results), len(self.targets))
        self.assertEqual(metrics["model_calls"], 3 + 1 + 8)
        self.assertEqual(calls[0], calls[1])
        self.assertTrue(all(row["relation"] == "supplement" for row in results.values()))

    def test_unparseable_pack_recovers_on_whole_batch_retry(self):
        class Broken(Exception):
            pass
        calls = []
        def model(prompt, payload):
            calls.append(payload)
            if len(calls) == 1:
                raise Broken("SECRET")
            return answer(prompt, payload)
        with self.assertLogs("research_core.increments", level="WARNING") as logs:
            results, metrics = self.run_compare("batch-retry", model, invalid_output=(Broken,))
        self.assertEqual(len(results), len(self.targets))
        self.assertEqual(metrics["model_calls"], 4)
        self.assertEqual(calls[0], calls[1])
        self.assertNotIn("SECRET", " ".join(logs.output))
        events = [json.loads(r.getMessage().split(" ", 1)[1]) for r in logs.records]
        self.assertEqual([e["kind"] for e in events if e["event"] == "request"],
                         ["base", "batch_retry", "base", "base"])
        self.assertEqual(sum(e["event"] == "batch_format_failure" for e in events), 1)

    def test_invalid_envelope_retries_batch_and_partial_response_does_not(self):
        calls = []
        def model(prompt, payload):
            calls.append(payload)
            if len(calls) == 1:
                return {"invalid-target": {}}
            return answer(prompt, payload)
        _, metrics = self.run_compare("envelope", model)
        self.assertEqual(metrics["model_calls"], 4)
        self.assertEqual(calls[0], calls[1])

    def test_distinct_candidate_sets_cannot_share_a_request(self):
        own = lambda t: {f"{t['id']}-{i}": atom(f"{t['id']}c{i}") for i in range(2)}
        def model(prompt, payload):
            self.assertEqual(len(payload["targets"]), 1)
            self.assertEqual(set(payload["candidate_pool"]), set(payload["targets"]["T1"]["candidates"]))
            return answer(prompt, payload)
        results, metrics = self.run_compare("distinct", model, own)
        self.assertEqual(metrics["model_calls"], len(self.targets))
        for target in self.targets:
            self.assertEqual(results[target["id"]]["related_ids"][0]["evidence_id"], f"E{target['id']}c0")

    def test_consecutive_equal_sets_share_pool_and_keep_individual_ranking(self):
        self.targets = [atom(f"t{i}") for i in range(4)]
        pools = [dict(list(self.priors.items())[:3]), dict(list(self.priors.items())[:3]),
                 dict(list(self.priors.items())[:2]), dict(list(self.priors.items())[:3])]
        def candidates(target):
            return pools[int(target["id"][-1])]
        def varying_rank(target, rows, *, cache=None):
            order = list(rows)
            return order[::-1] if target["id"] == "Et1" else order
        payloads = []
        def model(prompt, payload):
            payloads.append(payload)
            for row in payload["targets"].values():
                self.assertEqual(set(row["candidates"]), set(payload["candidate_pool"]))
            return answer(prompt, payload)
        results, metrics = increments.compare_candidates(rows_for(self.targets, candidates), model, varying_rank,
                                                          {}, {}, self.root / "sets")
        self.assertEqual(metrics["model_calls"], 3)
        self.assertEqual([len(p["targets"]) for p in payloads], [2, 1, 1])
        first = payloads[0]["targets"]
        self.assertEqual(first["T1"]["candidates"], first["T2"]["candidates"][::-1])
        self.assertEqual(results["Et0"]["related_ids"][0]["evidence_id"], "Eprior0")
        self.assertEqual(results["Et1"]["related_ids"][0]["evidence_id"], "Eprior2")

    def test_nonmodel_target_breaks_consecutive_pack(self):
        a, middle, b = [atom(f"t{i}") for i in range(3)]
        pool = {k: ("old", v) for k, v in list(self.priors.items())[:3]}
        rows = [(a["id"], a, pool, 3, None, "all"),
                (middle["id"], middle, {}, 0, None, "all"),
                (b["id"], b, pool, 3, None, "all")]
        calls = []
        def model(prompt, payload):
            calls.append(len(payload["targets"]))
            return answer(prompt, payload)
        _, metrics = increments.compare_candidates(rows, model, rank, {}, {}, self.root / "intervening")
        self.assertEqual(calls, [1, 1])
        self.assertEqual(metrics["model_calls"], 2)

    def test_grouped_and_single_target_results_match_for_changing_sets(self):
        self.targets = [atom(f"t{i}") for i in range(4)]
        def candidates(target):
            count = 2 if target["id"] == "Et2" else 3
            return dict(list(self.priors.items())[:count])
        grouped, _ = self.run_compare("varying-grouped", answer, candidates)
        with patch.object(increments, "MAX_TARGETS", 1):
            single, _ = self.run_compare("varying-single", answer, candidates)
        self.assertEqual(grouped, single)

    def test_checkpoint_survives_repacking(self):
        self.run_compare("same", answer)
        with patch.object(increments, "MAX_TARGETS", 3):
            _, metrics = self.run_compare("same", lambda *_: self.fail("every decision is saved per target"))
        self.assertEqual(metrics["model_calls"], 0)

    def test_relevance_prompt_is_sent_and_changes_checkpoint_identity(self):
        seen = []
        def model(prompt, payload):
            seen.append(prompt)
            return answer(prompt, payload)
        self.run_compare("prompt-identity", model)
        self.assertTrue(seen)
        self.assertTrue(all("A candidate is RELATED to the target" in prompt for prompt in seen))
        self.assertTrue(all("Unknown common origin requires pending" in prompt for prompt in seen))
        self.assertTrue(all("choose pending only when independence\nand common origin cannot be determined. "
                            "If source words document independent collection,\nfollow rule 2 for corroboration."
                            in prompt for prompt in seen))
        with patch.object(increments, "PROMPT", increments.PROMPT + "\nchanged"):
            _, metrics = self.run_compare("prompt-identity", model)
        self.assertEqual(metrics["model_calls"], 3)

    def test_progress_reports_decided_targets_and_requests(self):
        seen = []
        self.run_compare("progress", answer, progress=lambda done, requests: seen.append((done, requests)))
        self.assertEqual(seen[-1], (len(self.targets), 3))
        self.assertEqual([done for done, _ in seen], sorted(done for done, _ in seen))

    def test_diagnostics_classify_errors_without_sensitive_content(self):
        self.targets = [atom(f"t{i}", size=10) for i in range(3)]
        self.targets[0]["summary"] = "SENSITIVE_SOURCE_CONTENT"
        def model(_, payload):
            if len(payload["targets"]) > 1:
                result = answer(_, payload)
                result.pop("T2")
                result["T3"]["related_ids"] = ["SENSITIVE_MODEL_REPLY"]
                return result
            return answer(_, payload)
        with self.assertLogs("research_core.increments", level="WARNING") as logs:
            rows, metrics = self.run_compare("diagnostics", model)
        self.assertEqual((len(rows), metrics["model_calls"]), (3, 3))
        self.assertNotIn("SENSITIVE_SOURCE_CONTENT", " ".join(logs.output))
        self.assertNotIn("SENSITIVE_MODEL_REPLY", " ".join(logs.output))
        events = [json.loads(record.getMessage().split(" ", 1)[1]) for record in logs.records]
        requests = [e for e in events if e["event"] == "request"]
        self.assertEqual([e["kind"] for e in requests], ["base", "repair", "repair"])
        self.assertEqual([e["round"] for e in requests], [0, 1, 1])
        self.assertTrue(all(e["input_bytes"] > 0 and e["elapsed_ms"] >= 0 for e in requests))
        validation = next(e for e in events if e["event"] == "base_validation")
        self.assertEqual((validation["targets"], validation["success"], validation["failed"]), (3, 1, 2))
        self.assertEqual(validation["failures"], [dict(target="T2", category="missing_target"),
                                                  dict(target="T3", category="invalid_reference",
                                                       in_pool_other_target=0, not_in_pool=1)])

    def test_reference_diagnostics_count_pool_membership_without_identifiers(self):
        result = increments.reference_diagnostics(
            {"related_ids": ["own", "other", "SENSITIVE_UNKNOWN_ID"]}, {"own"}, {"own", "other"})
        self.assertEqual(result, dict(in_pool_other_target=1, not_in_pool=1))
        self.assertNotIn("SENSITIVE_UNKNOWN_ID", json.dumps(result))

    def test_repair_reference_is_classified_against_its_isolated_pool(self):
        self.targets = [atom("t0"), atom("t1")]
        def model(prompt, payload):
            out = answer(prompt, payload)
            out["T1"]["related_ids"] = ["SENSITIVE_UNKNOWN_ID"]
            return out
        with self.assertLogs("research_core.increments", level="WARNING") as logs:
            with self.assertRaises(ValueError):
                self.run_compare("repair-reference", model)
        self.assertNotIn("SENSITIVE_UNKNOWN_ID", " ".join(logs.output))
        events = [json.loads(record.getMessage().split(" ", 1)[1]) for record in logs.records]
        repair = next(e for e in events if e["event"] == "repair_validation")
        self.assertEqual((repair["in_pool_other_target"], repair["not_in_pool"]), (0, 1))

    def test_diagnostic_category_is_a_fixed_enum(self):
        cases = {
            "T1: missing decision: T1": "missing_target",
            "invalid top-level decision target IDs; return only: T1": "format_error",
            "T3: related_ids contains IDs outside this target's candidates; allowed: C1": "invalid_reference",
            "T1: reason must be a nonempty string": "relation_reason",
            "T2: existing numeric series cannot be new; compare observation periods and releases: C1": "numeric_series",
            "SECRET UNRECOGNIZED ERROR": "other",
        }
        for message, category in cases.items():
            with self.subTest(category=category):
                self.assertEqual(increments.diagnostic_category(message), category)


def judge(prompt, payload, **_):
    if "targets" not in payload:
        return {"fields": {}}
    return {alias: dict(relation="pending", related_ids=[], increment="", reason="模拟") for alias in payload["targets"]}


class Publication(unittest.TestCase):
    """Background job, status and receipt over a real intake batch in a temporary library."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(host, "model", judge))
        self.worker = jobs_mod.BackgroundWorker()
        self.addCleanup(self.worker.pool.shutdown, wait=True)

    def batch(self):
        folder, _ = library_ingest.initialize_batch(
            self.root, [("first.txt", "机构A预计2026年石油GDP增长6.5%。\n".encode()),
                        ("second.txt", "机构A认为石油增产是增长动力。\n".encode())],
            provider="deepseek", api_key="fixture-key", credential_secret="fixture-secret")
        retrieval(folder, "fixture")
        state = projects_mod.read_project(folder)
        state.update(phase="evidence_review", catalog_run="fixture-catalog")
        projects_mod.save(folder / "state.json", state)
        return folder, state

    def start(self, folder, state, sources=None, closing=False):
        return library_publish.start(self.root, folder, state, "fixture-key", sources, self.worker, closing=closing)

    def wait(self, folder, limit=30):
        deadline = monotonic() + limit
        while self.worker.progress(folder) is not None:
            self.assertLess(monotonic(), deadline, "job did not finish")
            sleep(0.02)

    def status(self, folder, state, sources=None):
        return library_publish.status(self.root, folder, state, sources, self.worker.progress(folder) is not None)

    def test_job_reports_live_progress_and_repeated_requests_follow_it(self):
        folder, state = self.batch()
        entered, release = Event(), Event()
        def model(prompt, payload, **_):
            entered.set()
            self.assertTrue(release.wait(20))
            return judge(prompt, payload)
        with patch.object(host, "model", model):
            self.assertTrue(self.start(folder, state))
            self.assertTrue(entered.wait(20))
            job = self.status(folder, state)
            self.assertEqual(job["kind"], "running")
            record = library_publish.read(folder)
            self.assertEqual((record["status"], record["stage"]), ("running", "assess"))
            self.assertEqual(record["total"], 2)
            self.assertGreaterEqual(record["requests"], 1)
            first = dict(record)
            # Another click, a refresh or another tab neither starts a job nor takes the lock.
            self.assertFalse(self.start(folder, state))
            self.assertFalse(self.start(folder, state, [row["source"] for row in state["sources"]]))
            self.assertEqual(library_publish.read(folder)["started"], first["started"])
            release.set()
            self.wait(folder)
        record = library_publish.read(folder)
        self.assertEqual((record["status"], record["done"], record["total"]), ("done", 2, 2))
        self.assertEqual(self.status(folder, projects_mod.read_project(folder))["kind"], "done")
        self.assertEqual(projects_mod.read_project(folder)["phase"], "library_committed")

    def test_identity_is_batch_and_source_snapshot(self):
        folder, state = self.batch()
        sources = [row["source"] for row in state["sources"]]
        whole = library_publish.identity(folder, state, None)
        self.assertEqual(whole, library_publish.identity(folder, state, sources[::-1]))
        self.assertNotEqual(whole, library_publish.identity(folder, state, sources[:1]))
        changed = dict(state, sources=[dict(row, hash="sha256:" + "0" * 64) for row in state["sources"]])
        self.assertNotEqual(whole, library_publish.identity(folder, changed, None))

    def test_write_lock_conflict_is_in_progress_not_failure(self):
        folder, state = self.batch()
        with patch.object(library_ingest.projects_mod, "project_lock", side_effect=Timeout("held")):
            self.start(folder, state)
            self.wait(folder)
        record = library_publish.read(folder)
        self.assertEqual(record["status"], "busy")
        self.assertIsNone(record["error"])
        job = self.status(folder, state)
        self.assertEqual(job["kind"], "running")
        # Once the competing writer is gone the saved job resumes and finishes.
        self.assertTrue(self.start(folder, state))
        self.wait(folder)
        self.assertEqual(self.status(folder, projects_mod.read_project(folder))["kind"], "done")

    def test_refresh_after_commit_reports_success_not_failure(self):
        folder, state = self.batch()
        with patch.object(library_ingest.projects_mod, "save", side_effect=OSError("closing the batch failed")):
            with self.assertRaises(OSError):
                library_ingest.publish_batch(self.root, folder, judge, sources=None)
        # The database holds the sources, but the page's request recorded a failure and the batch is still open.
        library_publish._save(folder, dict(identity=library_publish.identity(folder, state, None), sources=None,
                                           status="failed", stage="commit", done=2, total=2, requests=1,
                                           error="Timeout", started=0, updated=0))
        job = self.status(folder, projects_mod.read_project(folder))
        self.assertEqual(job["kind"], "done")
        self.assertEqual(projects_mod.read_project(folder)["phase"], "evidence_review")
        # Resuming only closes the batch: nothing is compared or written twice.
        self.assertTrue(self.start(folder, projects_mod.read_project(folder)))
        self.wait(folder)
        self.assertEqual(projects_mod.read_project(folder)["phase"], "library_committed")
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(len(storage.current_atoms(db)), 2)

    def refresh(self, folder, sources=None):
        """What one page render does: reconcile, and start the closing job when the UI would."""
        state = projects_mod.read_project(folder)
        job = self.status(folder, state, sources)
        if library_publish.needs_closing(state, sources, job):
            self.start(folder, state, sources, closing=True)
            self.wait(folder)
        return job

    def committed_but_open(self, folder, state):
        with patch.object(library_ingest.projects_mod, "save", side_effect=OSError("closing the batch failed")):
            with self.assertRaises(OSError):
                library_ingest.publish_batch(self.root, folder, judge, sources=None)

    def test_persistent_close_failure_is_shown_and_not_restarted_on_every_refresh(self):
        folder, state = self.batch()
        self.committed_but_open(folder, state)
        real = library_ingest.publish_batch
        with patch.object(library_ingest, "publish_batch",
                          side_effect=OSError("磁盘只读")) as closing_call:
            kinds = [self.refresh(folder)["kind"] for _ in range(6)]
            self.assertEqual(closing_call.call_count, 1)
        self.assertEqual(kinds[0], "done")
        self.assertEqual(set(kinds[1:]), {"close_failed"})
        job = self.status(folder, projects_mod.read_project(folder))
        self.assertEqual(job["kind"], "close_failed")
        self.assertIn("磁盘只读", job["record"]["error"])
        self.assertFalse(library_publish.needs_closing(projects_mod.read_project(folder), None, job))
        # The researcher retries explicitly; a transient failure then recovers.
        with patch.object(library_ingest, "publish_batch", wraps=real) as retry:
            self.assertTrue(self.start(folder, projects_mod.read_project(folder), None, closing=True))
            self.wait(folder)
            self.assertEqual(retry.call_count, 1)
        self.assertEqual(projects_mod.read_project(folder)["phase"], "library_committed")
        self.assertEqual(self.status(folder, projects_mod.read_project(folder))["kind"], "done")

    def test_transient_close_failure_recovers_on_first_refresh(self):
        folder, state = self.batch()
        self.committed_but_open(folder, state)
        self.assertEqual(self.refresh(folder)["kind"], "done")
        self.assertEqual(projects_mod.read_project(folder)["phase"], "library_committed")

    def interrupted(self, folder, state):
        library_publish._save(folder, dict(identity=library_publish.identity(folder, state, None), sources=None,
                                           status="running", stage="assess", done=1, total=2, requests=1,
                                           error=None, started=1.0, updated=1.0))

    def test_interrupted_job_without_credential_is_actionable_not_running(self):
        folder, state = self.batch()
        self.interrupted(folder, state)
        job = self.status(folder, state)
        self.assertTrue(job["interrupted"])
        self.assertFalse(library_publish.can_resume(state, None))
        self.assertTrue(library_publish.can_resume(state, "fixture-key"))
        self.assertTrue(library_publish.can_resume(dict(state, provider="chatgpt"), None))
        # An executing job is not interrupted.
        self.assertFalse(library_publish.status(self.root, folder, state, None, True)["interrupted"])

    def test_interrupted_chatgpt_job_ends_in_failure_instead_of_running_forever(self):
        folder, state = self.batch()
        state = dict(state, provider="chatgpt")
        self.interrupted(folder, state)
        with patch.object(jobs_mod.chatgpt, "local_mode", return_value=False):
            self.assertTrue(self.start(folder, state))
            self.wait(folder)
        job = self.status(folder, state)
        self.assertEqual(job["kind"], "failed")
        self.assertIn("不可用", job["record"]["error"])
        self.assertFalse(job["interrupted"])

    def test_stale_running_record_is_resumable_after_restart(self):
        folder, state = self.batch()
        library_publish._save(folder, dict(identity=library_publish.identity(folder, state, None), sources=None,
                                           status="running", stage="assess", done=1, total=2, requests=1,
                                           error=None, started=1.0, updated=1.0))
        job = self.status(folder, state)
        self.assertEqual((job["kind"], job["own"]), ("running", True))
        self.assertTrue(self.start(folder, state))
        self.assertEqual(library_publish.read(folder)["started"], 1.0)
        self.wait(folder)
        self.assertEqual(self.status(folder, projects_mod.read_project(folder))["kind"], "done")

    def test_real_failure_is_failed_and_partial_save_is_distinguished(self):
        folder, state = mixed_intake(self.root)
        pause_mixed_intake(folder, state)
        by_label = {row["label"]: row["source"] for row in state["sources"]}
        word, html = by_label["report.docx"], by_label["public.html"]
        sources = [word, html]
        self.assertEqual(self.status(folder, state, sources)["kind"], "idle")
        # Word is saved first; the combined confirmation later fails for another reason.
        self.assertEqual(library_ingest.publish_batch(self.root, folder, judge, sources=[word]), 1)
        library_publish._save(folder, dict(identity=library_publish.identity(folder, state, sources), sources=sources,
                                           status="failed", stage="assess", done=0, total=1, requests=1,
                                           error="模型额度不足", started=0, updated=0))
        job = self.status(folder, state, sources)
        self.assertEqual((job["kind"], job["committed"]), ("partial", {word}))
        library_publish._save(folder, dict(identity=library_publish.identity(folder, state, [html]), sources=[html],
                                           status="failed", stage="assess", done=0, total=1, requests=1,
                                           error="模型额度不足", started=0, updated=0))
        self.assertEqual(self.status(folder, state, [html])["kind"], "failed")
        # A real model failure through the job leaves a failed record carrying the reason, with the key redacted.
        def broken(prompt, payload, **_):
            raise ValueError("fixture-key 无效")
        with patch.object(host, "model", broken), patch.object(library_ingest, "publish_batch",
                                                              side_effect=ValueError("fixture-key 无效")):
            self.start(folder, state, [html])
            self.wait(folder)
        record = library_publish.read(folder)
        self.assertEqual(record["status"], "failed")
        self.assertNotIn("fixture-key", record["error"])
        self.assertEqual(self.status(folder, state, [html])["kind"], "failed")


if __name__ == "__main__":
    unittest.main()
