"""Shared project scope and the existing Synthesize/Analyze publication gates."""
from pathlib import Path
import json
from io import BytesIO
from zipfile import ZipFile
from contextlib import closing
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from research_app import library_admin, library_artifacts, library_changes, library_ingest, library_projects as projects, library_transfer, search, storage
from research_app import jobs as jobs_mod
from research_core import common, ingest, report, retrieve
from research_app import host
from research_core import analyze
from research_core import selection
from research_core import document
from research_app.stages.synthesis import pipeline as pipeline_mod
from research_app.stages.extraction import batches as batches_mod
from research_app import projects as projects_mod
from test_synthesize import retrieval, candidate, section_model, stubbed_run, TASK
from test_atom_workflow import AtomWorkflow, word_document
from test_extraction_quality import confirmation_adapter, unparsed_layout_document
from test_analyze import valid_candidate, CONTRACT, TASK_A
from test_business_profile import SimulatedModel, timed, peer
from selection_fixture import select as select_fixture


class CumulativeCalls(unittest.TestCase):
    def test_progress_accumulates_each_category_across_attempts(self):
        state = dict(calls_total=4, model_calls=3, model_call_counts={"repair": 2},
                     empty_repair_responses=1, skipped_repairs={"invalid": 2}, reused_steps=3)
        progress = jobs_mod.JobProgress()
        progress.record(category="repair")
        progress.record(category="outline")
        progress.record_empty_repair()
        progress.record_skipped_repair("invalid")
        progress.record_reuse()
        jobs_mod.account_progress(state, progress)
        self.assertEqual((state["model_calls"], state["calls_total"]), (5, 6))
        self.assertEqual(state["model_call_counts"], {"repair": 3, "outline": 1})
        self.assertEqual((state["empty_repair_responses"], state["skipped_repairs"], state["reused_steps"]),
                         (2, {"invalid": 3}, 4))

    def test_new_project_defaults_and_explicit_choices_are_stored(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            default = projects.create(root, "默认", "目标")
            explicit = projects.create(root, "显式", "目标", provider="chatgpt",
                                       ai_settings={"model_name": "gpt-6.1-terra", "reasoning_effort": "high"})
            claude = projects.create(root, "备用", "目标", provider="claude")
            with closing(storage.open_library(root / "research.db")) as db:
                states = [projects.read_state(db, pid) for pid in (default, explicit, claude)]
            self.assertEqual((states[0]['provider'], states[0]['ai_settings']),
                             ('chatgpt', {'model_name': 'gpt-6.2-sol', 'reasoning_effort': 'medium'}))
            self.assertEqual(states[1]['ai_settings'],
                             {'model_name': 'gpt-6.1-terra', 'reasoning_effort': 'high'})
            self.assertEqual((states[2]['provider'], states[2]['ai_settings']['model_name']),
                             ('claude', 'claude-sonnet-5-6'))

    def test_total_survives_a_new_run_and_old_projects_say_not_recorded(self):
        with TemporaryDirectory() as temp:
            pid = projects.create(Path(temp), "测试", "目标")
            with closing(storage.open_library(Path(temp) / "research.db")) as db:
                state = projects.read_state(db, pid)
            self.assertEqual(state["calls_total"], 0)
        jobs_mod.add_calls(state, 42)
        state.update(phase="draft_review")
        jobs_mod.reset_execution(state, "synthesis_queued", {"synth_run": "r2"})
        self.assertNotIn("model_calls", state)
        jobs_mod.add_calls(state, 19)
        self.assertEqual((state["model_calls"], state["calls_total"]), (19, 61))
        self.assertEqual(jobs_mod.calls_total_text(state), "累计 61 次 AI 调用")
        legacy = dict(model_calls=19)
        jobs_mod.add_calls(legacy, 2)
        self.assertNotIn("calls_total", legacy)
        self.assertEqual(jobs_mod.calls_total_text(legacy), "累计 AI 调用次数：未记录")


class SharedProjects(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        with patch.object(host,"model",return_value={"fields":{}}):
            folder,_ = library_ingest.initialize_batch(self.root,[
                ("a.txt","机构A预计2026年石油GDP增长6.5%。\n机构A认为石油增产是增长动力。".encode()),
                ("b.txt","机构B预计2026年石油GDP增长7.2%。\n机构B认为生产配额放宽促进产出增长。".encode()),
            ],provider="deepseek",api_key="test",credential_secret="test")
        retrieval(folder,"fixture")
        state = projects_mod.read_project(folder)
        state.update(phase="evidence_review",catalog_run="fixture-catalog")
        projects_mod.save(folder/"state.json",state)
        library_ingest.publish_batch(self.root,folder,lambda p,x: {
            eid:dict(relation="pending",related_ids=[],increment="",reason="模拟") for eid in x["targets"]})
        self.db = storage.open_library(self.root/"research.db")
        self.addCleanup(self.db.close)
        self.project = projects.create(self.root,"石油","石油GDP预测")

    def model(self,prompt,payload):
        return select_fixture(payload)

    def test_shared_selection_and_existing_downstream(self):
        run,verified = projects.select(self.root,self.project,{"query":"预计"},"确认预测范围",self.model)
        folder = projects.folder_for(self.root,self.project)
        self.assertFalse((folder/"sources").exists())
        self.assertFalse((folder/"library").exists())
        plan,audit,evidence,_ = projects.read_selection(self.root,self.project,run)
        self.assertEqual(len(evidence),2)
        self.assertEqual(audit["evidence_count"],2)
        self.assertEqual(verified[3],projects.read_selection(self.root,self.project,run)[3])
        self.assertEqual(len(storage.selected_atoms(self.db,self.project,run)),2)
        self.assertEqual(plan["scope"]["query"],"预计")
        original = next(iter(evidence.values()))
        library_admin.set_source_active(self.db,original["source_id"],None)
        library_admin.update_book(self.db,original["source_hash"],{"title":"新书目"},"report","核对")
        self.assertEqual(projects.read_selection(self.root,self.project,run),verified)
        task = dict(TASK,objective=plan["objective"])
        document.prepare(folder,run,"S",task)
        _,work = common.run_paths(folder,"S","synthesize")
        c,md = candidate(evidence)
        projects_mod.save(work/"candidate.json",c)
        (work/"candidate.md").write_text(md,encoding="utf-8")
        self.assertEqual(document.finish(folder,"S")["status"],"provisional")
        analyze.prepare(folder,run,"S","A",dict(objective=plan["objective"],language="zh-CN",scope_confirmation="确认"))
        _,_,analysis_evidence = analyze.context(folder,"A")
        self.assertEqual(analysis_evidence,evidence)

    def test_confirmed_unparsed_content_is_disclosed_in_the_synthesis_limitations(self):
        raw = unparsed_layout_document()
        with patch.object(host, "model", return_value={"fields": {}}):
            batch, _ = library_ingest.initialize_batch(self.root, [("layout.docx", raw)],
                provider="deepseek", api_key="test", credential_secret="test")
        source = projects_mod.read_project(batch)["sources"][0]["source"]
        issues = ingest.parse_document(raw, source)["issues"]
        common.write_json(batch / "adapters.json", {source: confirmation_adapter(raw, issues)})
        retrieve.plan(str(batch), "confirm", adapter_path=batch / "adapters.json")
        retrieval(batch, "fixture")
        state = projects_mod.read_project(batch)
        state.update(phase="evidence_review", catalog_run="fixture-catalog")
        projects_mod.save(batch / "state.json", state)
        library_ingest.publish_batch(self.root, batch, lambda p, x: {
            eid: dict(relation="pending", related_ids=[], increment="", reason="模拟") for eid in x["targets"]})

        run, _ = projects.select(self.root, self.project, {"query": "预计"}, "确认预测范围", self.model)
        folder = projects.folder_for(self.root, self.project)
        snapshot, evidence = document.upstream(folder, run)
        self.assertEqual(list(snapshot["confirmed_issues"].values()), [issues])
        plan = projects.read_selection(self.root, self.project, run)[0]
        document.prepare(folder, run, "S", dict(TASK, objective=plan["objective"]))
        _, work = common.run_paths(folder, "S", "synthesize")
        c, md = candidate(evidence)
        projects_mod.save(work / "candidate.json", c)
        (work / "candidate.md").write_text(md, encoding="utf-8")
        self.assertEqual(document.finish(folder, "S")["status"], "provisional")
        published = (folder / "output" / "S" / "synthesis.md").read_text(encoding="utf-8")
        self.assertIn("有内容未解析，经研究者确认后继续处理", published)
        self.assertIn("合并单元格（行列对应可能错位）", published)
        self.assertIn("word/media/background.png", published.replace("\\", ""))

    def test_selection_reads_increment_context_in_one_query(self):
        candidates = search.query_library(self.db, query="预计")
        self.assertEqual(len(candidates), 2)
        missing, _ = candidates[0]
        version, atom = candidates[1]
        with storage.transaction(self.db):
            self.db.execute("DELETE FROM increments WHERE target_hash=?", (missing,))
        payload, = self.db.execute("SELECT payload FROM increments WHERE target_hash=?", (version,)).fetchone()
        statements = []
        open_library = storage.open_library

        def traced(path):
            db = open_library(path)
            db.set_trace_callback(statements.append)
            return db

        with patch.object(storage, "open_library", side_effect=traced):
            _, verified = projects.select(self.root, self.project, {"query": "预计"}, "确认预测范围", self.model)
        self.assertEqual(verified[0]["increments"], {"decisions": {atom["id"]: json.loads(payload)}})
        self.assertEqual(sum("SELECT " in sql and "FROM increments" in sql for sql in statements), 1)

    def test_selection_reasons_are_not_language_filtered(self):
        def model(prompt, payload):
            return select_fixture(payload, lambda _: dict(role="direct", reason="Relevant to the question"))
        run, _ = projects.select(self.root, self.project, {"query": "预计"}, "确认预测范围", model)
        plan, _, evidence, _ = projects.read_selection(self.root, self.project, run)
        self.assertTrue(evidence)
        self.assertTrue(all(row["reason"] == "Relevant to the question" for row in plan["decisions"].values()))

    @staticmethod
    def reviewer(decide):
        """A selection model whose final decision for each atom row comes from decide(row)."""
        def model(prompt, payload):
            return select_fixture(payload, decide)

        return model

    def test_selection_report_explains_exclusions_and_forecast_coverage(self):
        def decide(row):
            if "机构B" in row["summary"]:
                return dict(role="exclude", reason="机构B的判断不在本研究范围")
            return dict(role="direct", reason="直接给出机构A的判断")
        run, _ = projects.select(self.root, self.project, {}, "确认全部资料", self.reviewer(decide))
        report = (projects.folder_for(self.root, self.project) / "output" / run / "report.html").read_text(encoding="utf-8")
        self.assertIn("逐项审查 4 条，选入 2 条（直接相关 2 条），未选入 2 条。", report)
        self.assertIn("未选入的信息及排除理由（2 条）", report)
        self.assertEqual(report.count("排除理由：</span>机构B的判断不在本研究范围"), 2)
        self.assertIn("机构B预计2026年石油GDP增长7.2%。", report)
        self.assertIn("候选中的预测/估计数据共 2 组（机构 × 指标 × 期间），已选 1 组，整组排除 1 组。", report)
        self.assertIn('<tr class="frozen"><td>机构A</td><td>石油GDP增速</td><td>2026</td><td>6.5%</td>'
                      '<td>已选（直接相关）</td><td>1</td></tr>', report)
        self.assertIn('<tr class="excluded"><td>机构B</td><td>石油GDP增速</td><td>2026</td><td>7.2%</td>'
                      '<td>排除</td><td>1</td></tr>', report)
        # The exclusions come from the reviewed candidates; only selected evidence is exported.
        _, _, evidence, _ = projects.read_selection(self.root, self.project, run)
        self.assertEqual(len(evidence), 2)

    def test_forecast_coverage_groups_years_and_marks_wholly_excluded_cells(self):
        def atom(eid, **fields):
            return dict(dict(information_type="预测/估计数据", original_institution="IMF", indicator="实际GDP增速",
                             reference_period="2027年", value="5", unit="%"), id=eid, **fields)
        candidates = {"E1": atom("E1"), "E2": atom("E2", reference_period="2027e", value="5"),
                      "E3": atom("E3", reference_period="unknown", attribution="ISPI", value="3.9",
                                 value_direction="down"),
                      "E4": atom("E4", value=None), "E5": atom("E5", information_type="事实数据"),
                      "E6": atom("E6", indicator="unknown", reference_period="2028f", value="4.1")}
        decisions = {"E1": dict(role="exclude", reason="重复"), "E2": dict(role="indirect", reason="图表"),
                     "E3": dict(role="exclude", reason="转引"), "E4": dict(role="direct", reason="无值"),
                     "E5": dict(role="direct", reason="事实"), "E6": dict(role="exclude", reason="缺指标")}
        rows = selection.forecast_coverage(candidates, decisions)
        self.assertEqual([(row["institution"], row["indicator"], row["period"], row["values"], row["status"],
                           row["evidence_ids"]) for row in rows], [
            ("IMF", "实际GDP增速", "2027", ["5%"], "frozen", ["E1", "E2"]),
            ("IMF", "未注明指标", "2028", ["4.1%"], "excluded", ["E6"]),
            ("IMF（经 ISPI 转引）", "实际GDP增速", "未注明期间", ["下降 3.9%"], "excluded", ["E3"])])
        self.assertEqual(selection.coverage_status(rows[0]), "已选（间接相关）")

    def test_selection_diff_marks_new_candidates_and_changed_versions(self):
        base = dict(decisions={"E1": dict(role="direct", reason="旧"), "E2": dict(role="exclude", reason="旧排除")},
                    candidate_versions={"E1": "a" * 64, "E2": "b" * 64})
        current = dict(decisions={"E1": dict(role="direct", reason="新"), "E2": dict(role="exclude", reason="新排除"),
                                  "E3": dict(role="indirect", reason="新资料")},
                       candidate_versions={"E1": "c" * 64, "E2": "b" * 64, "E3": "d" * 64})
        diff = selection.selection_diff(base, current, dict.fromkeys(["E1", "E2", "E3"], {}))
        self.assertEqual(diff["rows"], [dict(id="E3", change="added", base=None, current=current["decisions"]["E3"],
                                             version_changed=False)])
        self.assertEqual((diff["base_included"], diff["current_included"], diff["shared"]), (1, 2, 1))
        self.assertEqual(selection.decision_text(None), "不在候选范围")
        reclassified = dict(current, decisions=dict(current["decisions"], E1=dict(role="indirect", reason="降级")))
        row, _ = selection.selection_diff(base, reclassified, dict.fromkeys(["E1", "E2", "E3"], {}))["rows"]
        self.assertEqual((row["id"], row["change"], row["version_changed"]), ("E1", "role", True))

    def test_shared_job_redacts_before_truncation(self):
        run, _ = projects.select(self.root, self.project, {"query": "预计"}, "确认", self.model)
        state = projects.read_state(self.db, self.project)
        key = "synthetic-test-api-key"
        message = "x" * 3990 + key
        def fail(*args):
            raise ValueError(message)
        with patch.dict(jobs_mod.JOBS, {"synthesis_queued": fail}):
            blocked = projects.run_job(self.root, self.project, state["revision"], "synthesis_queued",
                                       api_key=key, generate=self.model, retrieve_run=run)
        self.assertEqual(blocked["phase"], "blocked")
        self.assertEqual(blocked["retry"], "synthesis_queued")
        self.assertEqual(blocked["error"], "x" * 3990 + "[密钥已隐藏]")

    def test_queued_job_clears_stale_block_before_background_run(self):
        run, _ = projects.select(self.root, self.project, {"query": "预计"}, "确认", self.model)
        state = projects.read_state(self.db, self.project)
        def offline(*args):
            raise host.ModelTransportError("无法连接 DeepSeek（已尝试 3 次）") from ConnectionError("reset by peer")
        with patch.dict(jobs_mod.JOBS, {"synthesis_queued": offline}):
            blocked = projects.run_job(self.root, self.project, state["revision"], "synthesis_queued",
                                       generate=self.model, retrieve_run=run)
        self.assertEqual((blocked["phase"], blocked["error_type"]), ("blocked", "ModelTransportError"))
        self.assertIn("ConnectionError: reset by peer", blocked["error_detail"])
        queued = projects.queue_job(self.root, self.project, blocked["revision"], "synthesis_queued")
        stored = projects.read_state(self.db, self.project)
        self.assertEqual(stored, queued)
        self.assertEqual((stored["phase"], stored["revision"]), ("synthesis_queued", blocked["revision"] + 1))
        self.assertFalse(set(jobs_mod.ERROR_FIELDS) & stored.keys())
        # A stale submission is a no-op; only the queued revision runs.
        self.assertEqual(projects.execute_job(self.root, self.project, blocked["revision"], generate=self.model), stored)
        with patch.dict(jobs_mod.JOBS, {"synthesis_queued": lambda folder, state, generate: state.update(phase="draft_review")}):
            done = projects.execute_job(self.root, self.project, queued["revision"], generate=self.model)
        self.assertEqual((done["phase"], done["revision"]), ("draft_review", queued["revision"] + 1))
        self.assertEqual(projects.read_state(self.db, self.project), done)

    def test_background_selection_blocks_with_cause_and_resumes(self):
        state = projects.read_state(self.db, self.project)
        queued = projects.queue_selection(self.root, self.project, state, {"query": "预计"}, "确认")
        self.assertEqual(projects.read_state(self.db, self.project)["phase"], projects.SELECTION_JOB)
        def offline(prompt, payload):
            raise host.ModelTransportError("无法连接 DeepSeek（已尝试 3 次）") from ConnectionError("reset by peer")
        blocked = projects.execute_job(self.root, self.project, queued["revision"], generate=offline)
        self.assertEqual((blocked["phase"], blocked["retry"]), ("blocked", projects.SELECTION_JOB))
        self.assertIn("ConnectionError: reset by peer", blocked["error_detail"])
        with self.assertRaisesRegex(ValueError, "unsupported"):
            projects.queue_job(self.root, self.project, blocked["revision"], "published")
        resumed = projects.run_job(self.root, self.project, blocked["revision"], projects.SELECTION_JOB,
                                   generate=self.model)
        self.assertEqual(resumed["phase"], "evidence_review", resumed.get("error"))
        self.assertNotIn("selection_request", resumed)
        self.assertEqual(len(storage.selected_atoms(self.db, self.project, resumed["catalog_run"])), 2)
        # Repeating the same scope reuses the frozen run and returns to the phase it was queued from.
        again = projects.queue_selection(self.root, self.project, resumed, {"query": "预计"}, "确认")
        same = projects.execute_job(self.root, self.project, again["revision"], generate=self.model)
        self.assertEqual((same["phase"], same["catalog_run"]), ("evidence_review", resumed["catalog_run"]))
        self.assertEqual(same["revision"], again["revision"] + 1)

    def test_blocked_selection_resumes_from_its_checkpoints(self):
        state = projects.read_state(self.db, self.project)
        queued = projects.queue_selection(self.root, self.project, state, {"query": "预计"}, "确认")
        def review_offline(prompt, payload):
            if "atoms" in payload:
                raise host.ModelTransportError("无法连接 DeepSeek")
            return self.model(prompt, payload)
        blocked = projects.execute_job(self.root, self.project, queued["revision"], generate=review_offline)
        self.assertEqual(blocked["phase"], "blocked")
        source_id, = self.db.execute("SELECT id FROM sources LIMIT 1").fetchone()
        library_admin.set_source_active(self.db, source_id, None)
        calls = []
        def model(prompt, payload):
            calls.append("atoms" in payload)
            return self.model(prompt, payload)
        resumed = projects.run_job(self.root, self.project, blocked["revision"], projects.SELECTION_JOB, generate=model)
        self.assertEqual(resumed["phase"], "evidence_review", resumed.get("error"))
        self.assertEqual(len(storage.selected_atoms(self.db, self.project, resumed["catalog_run"])), 2)
        # The saved group decisions are reused; only the failed classification runs again.
        self.assertEqual(calls, [True])

    def test_blocked_selection_can_return_to_its_starting_phase(self):
        state = projects.read_state(self.db, self.project)
        queued = projects.queue_selection(self.root, self.project, state, {"query": "预计"}, "确认")
        def offline(prompt, payload):
            raise host.ModelTransportError("无法连接 DeepSeek")
        blocked = projects.execute_job(self.root, self.project, queued["revision"], generate=offline)
        back = projects.queue_job(self.root, self.project, blocked["revision"], "new")
        self.assertEqual(back["phase"], "new")
        self.assertFalse(set(jobs_mod.ERROR_FIELDS) & back.keys())

    def test_interrupted_synthesis_reuses_saved_reply_through_execute_job(self):
        run, _ = projects.select(self.root, self.project, {"query": "预计"}, "确认", self.model)
        state = projects.read_state(self.db, self.project)
        queued = projects.queue_job(self.root, self.project, state["revision"], "synthesis_queued",
                                    synth_run="resume", retrieve_run=run)
        requests = []
        attempts = []
        def transport(prompt, payload, **kwargs):
            requests.append(prompt)
            return {"answer": "saved"}
        def job(folder, state, generate):
            self.assertEqual(generate("Plan one coherent outline", {}), {"answer": "saved"})
            attempts.append(1)
            if len(attempts) == 1:
                raise KeyboardInterrupt
            state["phase"] = "draft_review"
        with patch.dict(jobs_mod.JOBS, {"synthesis_queued": job}):
            progress = jobs_mod.JobProgress()
            generate = progress.counted(transport, phase="synthesis_queued")
            with self.assertRaises(KeyboardInterrupt):
                projects.execute_job(self.root, self.project, queued["revision"], generate=generate, progress=progress)
            progress = jobs_mod.JobProgress()
            generate = progress.counted(transport, phase="synthesis_queued")
            done = projects.execute_job(self.root, self.project, queued["revision"], generate=generate, progress=progress)
        self.assertEqual(requests, ["Plan one coherent outline"])
        self.assertEqual(progress.reused, 1)
        self.assertEqual((done["model_calls"], done["model_call_counts"], done["reused_steps"]),
                         (1, {"outline": 1}, 1))
        self.assertEqual(self.db.execute("SELECT count(*) FROM project_files WHERE project_id=? AND path LIKE ?",
                                         (self.project, "checkpoints/resume/responses/%")).fetchone()[0], 1)

    def test_calls_of_a_killed_attempt_stay_counted(self):
        run, verified = projects.select(self.root, self.project, {"query": "预计"}, "确认", self.model)
        state = projects.read_state(self.db, self.project)
        queued = projects.queue_job(self.root, self.project, state["revision"], "synthesis_queued",
                                    synth_run="killed", task=dict(TASK, objective=verified[0]["objective"]),
                                    retrieve_run=run)

        def job(calls, killed):
            def work(folder, state, generate):
                for _ in range(calls):
                    generate.run_progress.record("步骤", "outline")
                if killed:
                    raise KeyboardInterrupt  # Not an Exception: nothing after the job runs, as in a kill.
                state["phase"] = "draft_review"
            return work

        def execute(calls, killed):
            progress = jobs_mod.JobProgress()
            generate = type("Generate", (), {"run_progress": progress})()
            with patch.dict(jobs_mod.JOBS, {"synthesis_queued": job(calls, killed)}):
                return projects.execute_job(self.root, self.project, queued["revision"],
                                            generate=generate, progress=progress)

        with self.assertRaises(KeyboardInterrupt):
            execute(2, True)
        done = execute(1, False)
        self.assertEqual(done["model_calls"], 3)
        self.assertEqual(done["calls_total"], state["calls_total"] + 3)
        self.assertFalse((projects.folder_for(self.root, self.project) / jobs_mod.CALL_LEDGER).exists())

    def test_blocked_reply_cache_is_captured_restored_and_retired(self):
        run, _ = projects.select(self.root, self.project, {"query": "预计"}, "确认", self.model)
        state = projects.read_state(self.db, self.project)
        queued = projects.queue_job(self.root, self.project, state["revision"], "synthesis_queued",
                                    synth_run="blocked-cache", retrieve_run=run)
        progress = jobs_mod.JobProgress()
        generate = progress.counted(lambda *a, **kw: {"answer": "saved"}, phase="synthesis_queued")
        def job(folder, state, generate):
            generate("Plan one coherent outline", {})
            raise ValueError("interrupted")
        with patch.dict(jobs_mod.JOBS, {"synthesis_queued": job}):
            blocked = projects.execute_job(self.root, self.project, queued["revision"],
                                           generate=generate, progress=progress)
        self.assertEqual((blocked["model_call_counts"], blocked["reused_steps"]), ({"outline": 1}, 0))
        path, digest = self.db.execute("SELECT path,hash FROM project_files WHERE project_id=? AND path LIKE ?",
                                       (self.project, "checkpoints/blocked-cache/responses/%")).fetchone()
        folder = projects.folder_for(self.root, self.project)
        (folder / path).unlink()
        projects.restore_project(self.root, self.project)
        self.assertTrue((folder / path).is_file())
        with self.assertRaisesRegex(ValueError, "待处理"):
            library_transfer.export_package(self.root)
        resumed = projects.queue_job(self.root, self.project, blocked["revision"], "synthesis_queued")
        progress = jobs_mod.JobProgress()
        generate = progress.counted(lambda *a, **kw: self.fail("cached request was resent"), phase="synthesis_queued")
        with patch.dict(jobs_mod.JOBS, {"synthesis_queued": job}):
            blocked = projects.execute_job(self.root, self.project, resumed["revision"],
                                           generate=generate, progress=progress)
        self.assertEqual((blocked["model_call_counts"], blocked["reused_steps"]), ({"outline": 1}, 1))
        projects.delete(self.root, self.project, blocked["revision"])
        self.assertFalse((self.root / library_artifacts.object_path(digest)).exists())

    def test_draft_and_publication_persist_only_changed_run_files(self):
        run,verified = projects.select(self.root,self.project,{"query":"预计"},"确认",self.model)
        state = projects.read_state(self.db,self.project)
        folder = projects.folder_for(self.root,self.project)
        synth_run = "shared-synthesis"
        task = dict(TASK,objective=verified[0]["objective"])
        compiled, markdown = candidate(verified[2])
        with patch.object(pipeline_mod, "run",side_effect=stubbed_run(compiled, markdown)):
            state = projects.run_job(self.root,self.project,state["revision"],"synthesis_queued",
                generate=self.model,synth_run=synth_run,task=task,retrieve_run=run)
        self.assertEqual(state["phase"],"draft_review",state.get("error"))
        state = projects.run_job(self.root,self.project,state["revision"],"publish_queued")
        self.assertEqual(state["phase"],"published",state.get("error"))
        before = dict(self.db.execute("SELECT path,hash FROM project_files WHERE project_id=?",(self.project,)))
        self.assertIn("output/shared-synthesis/synthesis.md",before)
        self.assertFalse(any(p.startswith("checkpoints/"+run+"/") for p in before))
        self.assertFalse(any(p.startswith("output/.synthesize-shared-synthesis/") for p in before))
        import shutil
        shutil.rmtree(folder)
        restored = projects.restore_project(self.root,self.project)
        self.assertEqual(restored,state)
        self.assertEqual(projects.read_selection(self.root,self.project,run),verified)
        self.assertEqual(document.reuse(folder,run,synth_run,task)["status"],"provisional")
        self.assertEqual(dict(self.db.execute("SELECT path,hash FROM project_files WHERE project_id=?",(self.project,))),before)

    def test_reuses_exact_review_without_model_calls(self):
        first,verified = projects.select(self.root,self.project,{"query":"预计"},"确认",self.model)
        def unavailable(*args,**kwargs):
            raise AssertionError("identical review must not call the model")
        state = projects.read_state(self.db,self.project)
        files = list(self.db.execute("SELECT path,hash FROM project_files WHERE project_id=?",(self.project,)))
        head = library_changes.head(self.db)
        with patch.object(projects.selection,"publish_shared",side_effect=AssertionError("must reuse publication")):
            second,reused = projects.select(self.root,self.project,{"query":"预计"},"确认",unavailable)
            self.assertEqual((first,verified),(second,reused))
            self.assertEqual(library_changes.head(self.db),head)
            self.assertEqual(projects.read_state(self.db,self.project),state)
            projects.create(self.root,"无关项目","无关问题")
            head = library_changes.head(self.db)
            self.assertEqual(projects.select(self.root,self.project,{"query":"预计"},"确认",unavailable),(first,verified))
            self.assertEqual(library_changes.head(self.db),head)
        self.assertEqual(list(self.db.execute("SELECT path,hash FROM project_files WHERE project_id=?",(self.project,))),files)
        for job in reused[0]["jobs"]:
            source = next(row for row in reused[0]["inventory"] if row["source"]==job["source"])
            meta = library_admin.source_version(self.db,source["source_hash"])[2]
            self.assertEqual(job["parse_checksum"],meta["acceptance"]["parse_checksum"])

    def test_selection_reuses_review_but_refreshes_changed_context(self):
        first, original = projects.select(self.root,self.project,{"query":"预计"},"确认",self.model)
        def unavailable(*args,**kwargs):
            raise AssertionError("unchanged review must not call the model")
        atom = next(iter(original[2].values()))
        library_admin.update_book(self.db,atom["source_hash"],{"title":"修订书目"},"report","核对")
        second, updated = projects.select(self.root,self.project,{"query":"预计"},"确认",unavailable)
        self.assertNotEqual(first,second)
        self.assertNotEqual(original[0]["books"],updated[0]["books"])
        self.assertEqual(original[0]["review_receipts"],updated[0]["review_receipts"])
        self.assertEqual(projects.select(self.root,self.project,{"query":"预计"},"确认",unavailable),(second,updated))
        versions = list(updated[0]["candidate_versions"].values())
        library_admin.record_origin(self.db,versions,"同一原始发布","核对来源")
        third, verified = projects.select(self.root,self.project,{"query":"预计"},"确认",unavailable)
        self.assertNotEqual(second,third)
        self.assertNotEqual(updated[0]["verification"],verified[0]["verification"])
        self.assertEqual(updated[0]["review_receipts"],verified[0]["review_receipts"])
        self.assertEqual(projects.select(self.root,self.project,{"query":"预计"},"确认",unavailable),(third,verified))

    def test_changed_candidate_set_is_reassessed_as_groups(self):
        first, original = projects.select(self.root,self.project,{"query":"预计"},"确认",self.model)
        atom = next(iter(original[2].values()))
        library_admin.set_source_active(self.db,atom["source_id"],None)
        calls = []
        def model(prompt,payload):
            calls.append(("groups" if "groups" in payload else "atoms",len(payload.get("groups", payload.get("atoms", [])))))
            return self.model(prompt,payload)
        second, updated = projects.select(self.root,self.project,{"query":"预计"},"确认",model)
        self.assertNotEqual(first,second)
        self.assertEqual(calls,[("groups",1), ("atoms",1)])
        self.assertEqual(set(updated[2]),set(original[2])-{atom["id"]})
        library_admin.set_source_active(self.db,atom["source_id"],atom["source_hash"])
        self.assertEqual(projects.select(self.root,self.project,{"query":"预计"},"确认",model),(first,original))
        self.assertEqual(calls,[("groups",1), ("atoms",1)])

    def test_delete_project_keeps_shared_evidence_and_other_project(self):
        other = projects.create(self.root, "其他研究", "石油GDP")
        run, _ = projects.select(self.root, self.project, {"query": "预计"}, "确认", self.model)
        other_run, _ = projects.select(self.root, other, {"query": "预计"}, "确认", self.model)
        removed = {row[0] for row in self.db.execute("SELECT hash FROM project_files WHERE project_id=?", (self.project,))}
        remaining = {row[0] for row in self.db.execute("SELECT hash FROM project_files WHERE project_id=?", (other,))}
        self.assertTrue(removed & remaining)
        state = projects.read_state(self.db, self.project)
        before = storage.current_atoms(self.db)
        with self.assertRaises(ValueError):
            projects.delete(self.root, self.project, state["revision"] - 1)
        from filelock import Timeout
        folder = projects.folder_for(self.root, self.project)
        lock = projects_mod.project_lock
        with lock(folder), patch.object(projects_mod, "project_lock",
                                        side_effect=lambda path, name="write", **kw: lock(path, name, timeout=0)):
            with self.assertRaises(Timeout):
                projects.delete(self.root, self.project, state["revision"])
        self.assertEqual(storage.current_atoms(self.db), before)
        self.assertTrue(folder.is_dir())
        projects.delete(self.root, self.project, state["revision"])
        self.assertEqual(storage.current_atoms(self.db), before)
        self.assertEqual([p["id"] for p in projects.list_projects(self.db)], [other])
        self.assertFalse(projects.folder_for(self.root, self.project).exists())
        self.assertEqual(self.db.execute("SELECT count(*) FROM selections WHERE project_id=?", (self.project,)).fetchone(), (0,))
        for digest in removed - remaining:
            self.assertFalse((self.root / library_artifacts.object_path(digest)).exists())
        for digest in remaining:
            self.assertTrue((self.root / library_artifacts.object_path(digest)).is_file())
        self.assertTrue(projects.read_selection(self.root, other, other_run)[2])

    def test_replaced_or_rolled_back_checkpoint_objects_are_retired(self):
        folder = projects.folder_for(self.root, self.project)
        checkpoint = folder / "checkpoints" / "fixture" / "step.json"
        common.atomic(checkpoint, b"first")
        with library_artifacts.transaction(self.db, self.root) as touched:
            library_artifacts.capture_run(self.db, self.root, self.project, folder, "fixture", touched)
        old = self.root / library_artifacts.object_path(common.digest(b"first"))
        self.assertTrue(old.exists())
        common.atomic(checkpoint, b"second")
        with library_artifacts.transaction(self.db, self.root) as touched:
            library_artifacts.capture_run(self.db, self.root, self.project, folder, "fixture", touched)
        current = self.root / library_artifacts.object_path(common.digest(b"second"))
        self.assertFalse(old.exists())
        self.assertTrue(current.exists())
        common.atomic(checkpoint, b"uncommitted")
        with self.assertRaises(RuntimeError):
            with library_artifacts.transaction(self.db, self.root) as touched:
                library_artifacts.capture_run(self.db, self.root, self.project, folder, "fixture", touched)
                raise RuntimeError("rollback")
        self.assertTrue(current.exists())
        self.assertFalse((self.root / library_artifacts.object_path(common.digest(b"uncommitted"))).exists())

    def test_reject_stale_selection_and_unconfirmed_scope(self):
        with self.assertRaises(ValueError):
            projects.select(self.root,self.project,{},"",self.model)
        def changed(prompt,payload):
            if "first" not in payload:
                projects.create(self.root,"另一个项目","问题")
            return self.model(prompt,payload)
        with self.assertRaisesRegex(ValueError,"资料库有变化"):
            projects.select(self.root,self.project,{},"确认全库",changed)

    def test_project_independent_and_tamper_detection(self):
        second = projects.create(self.root,"第二项目","石油GDP预测")
        r1,_ = projects.select(self.root,self.project,{"query":"预计"},"确认",self.model)
        r2,_ = projects.select(self.root,second,{"query":"预计"},"确认",self.model)
        self.assertEqual(storage.selected_atoms(self.db,self.project,r1),storage.selected_atoms(self.db,second,r2))
        path = projects.folder_for(self.root,self.project)/"output"/r1/"evidence.jsonl"
        path.write_text("{}",encoding="utf-8")
        with self.assertRaises(ValueError):
            projects.read_selection(self.root,self.project,r1)


class EndToEndLibrary(unittest.TestCase):
    def test_intake_increment_selection_synthesis_analysis_and_restore(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            fixture = AtomWorkflow()
            raw = word_document()
            def extract(prompt, data):
                if "Compare each target atom" in prompt:
                    return {alias: dict(relation="pending", related_ids=[],
                        increment="", reason="同批不同主张待判断") for alias in data["targets"]}
                return fixture.extraction(prompt, data)
            transport = SimulatedModel(extract, delay=0)
            def initialize(uploads):
                with patch.object(host, "model", return_value={"fields": {}}):
                    return library_ingest.initialize_batch(root, uploads, provider="deepseek",
                        api_key="test", credential_secret="test")
            folder, duplicates = initialize([("first.docx", raw)])
            self.assertEqual(duplicates, [])
            state = projects_mod.read_project(folder)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            timed("shared_intake_extract", lambda: batches_mod.retrieve_job(folder, state, transport), transport)
            self.assertEqual(state["phase"], "evidence_review")
            projects_mod.save(folder/"state.json", state)
            def no_model(*_):
                self.fail("unexpected model request")
            self.assertEqual(library_ingest.publish_batch(root, folder, transport), 1)
            library_ingest.finish_batch(root, folder)
            self.assertEqual(initialize([("exact.docx", raw)]), (None, ["exact.docx"]))
            # Different container bytes, identical document body.
            altered = BytesIO(raw)
            with ZipFile(altered, "a") as archive:
                archive.comment = b"Repackaged copy"
            copy, _ = initialize([("copy.docx", altered.getvalue())])
            state = projects_mod.read_project(copy)
            state.update(retrieve_run="catalog", feedback=[], correct=[])
            batches_mod.retrieve_job(copy, state, transport)
            projects_mod.save(copy/"state.json", state)
            self.assertEqual(library_ingest.publish_batch(root, copy, no_model), 1)
            library_ingest.finish_batch(root, copy)
            with closing(storage.open_library(root/"research.db")) as db:
                self.assertEqual(len(storage.current_atoms(db)), 8)
                self.assertEqual(db.execute("SELECT count(*) FROM increments WHERE json_extract(payload,'$.relation')='duplicate'").fetchone(), (4,))
                project = projects.create(root, "Tourism views", "Tourism views")
                def select_model(_, payload):
                    return select_fixture(payload)
                run, verified = projects.select(root, project, {"query":"tourism"}, "Tourism views", select_model)
                self.assertEqual(len(verified[2]), 2)
                evidence = verified[2]
                statement, = {row["summary"].rstrip(".。") for row in evidence.values()}
                claim = dict(text=statement, evidence_ids=list(evidence))
                def model(prompt, payload):
                    if prompt.startswith("COLLABORATION"):
                        return peer(prompt, payload)
                    if "Synthesize all evidence" in prompt:
                        return dict(title="旅游需求展望", blocks=[dict(kind="paragraph",
                            claims=[claim])], abstract=[claim],
                            important_evidence=list(evidence), omissions={}, limitations=["模拟测试"])
                    if "Only return an object with directions" in prompt:
                        direction = dict(question="旅游需求前景如何？", value="解释", hypothesis="需求改善", method="ACH",
                                         gap="缺实际数据", limitation="合成资料", evidence_ids=[next(iter(evidence))])
                        return dict(directions=[direction], recommendation="建议研究机制",
                                    proposal=CONTRACT, next_question=None, gaps=["缺统计"])
                    return valid_candidate(evidence)
                generator = SimulatedModel(section_model(model, title="旅游需求展望", topic="旅游需求"), delay=0)
                state = projects.read_state(db, project)
                task = dict(TASK, objective=verified[0]["objective"])
                state = projects.run_job(root, project, state["revision"], "synthesis_queued",
                    generate=generator, synth_run="S", task=task, retrieve_run=run)
                self.assertEqual(state["phase"], "draft_review", state.get("error"))
                state = projects.run_job(root, project, state["revision"], "publish_queued")
                self.assertEqual(state["phase"], "published", state.get("error"))
                state = projects.run_job(root, project, state["revision"], "analysis_explore_queued",
                    generate=generator, analysis_run="A", analysis_revision=0,
                    analysis_request=dict(retrieve_run=run, synthesis_run="S", task=TASK_A))
                self.assertEqual(state["phase"], "analysis_review", state.get("error"))
                state = projects.run_job(root, project, state["revision"], "analysis_execute_queued", generate=generator)
                self.assertEqual(state["phase"], "analysis_published", state.get("error"))
                work = projects.folder_for(root, project)
                self.assertEqual(analyze.verify(work, "A")["status"], "provisional")
                files = dict(db.execute("SELECT path,hash FROM project_files WHERE project_id=?", (project,)))
                import shutil
                shutil.rmtree(work)
                self.assertEqual(projects.restore_project(root, project), state)
                self.assertEqual(analyze.verify(work, "A")["status"], "provisional")
                self.assertEqual(dict(db.execute("SELECT path,hash FROM project_files WHERE project_id=?", (project,))), files)

                # Render all four actual report kinds, not merely a synthetic HTML table.
                import pymupdf
                accepted_page = report.evidence_report(storage.current_atoms(db), {}, "provisional")
                selection_page = (work / "output" / run / "report.html").read_bytes()
                reports = ((accepted_page, "信息提取报告"), (selection_page, "相关信息选取"),
                           ((work / "output/S/synthesis.html").read_bytes(), "旅游需求展望"),
                           ((work / "output/A/analysis.html").read_bytes(), "分析逻辑"))
                for page, marker in reports:
                    with self.subTest(report=marker), pymupdf.open(stream=report.report_pdf(page), filetype="pdf") as pdf:
                        text = "".join("".join(p.get_text().split()) for p in pdf)
                        self.assertIn(marker, text)
                        self.assertTrue(all(p.get_text().strip() for p in pdf))
                        for p in pdf:
                            self.assertTrue(all(p.rect.contains(pymupdf.Rect(word[:4])) for word in p.get_text("words")))
                for page, marker in reports[:2]:
                    md = report.report_markdown(page).decode("utf-8")
                    self.assertIn(marker, md)
                self.assertIn("旅游需求展望", (work / "output/S/synthesis.md").read_text(encoding="utf-8"))
                self.assertIn("分析逻辑", (work / "output/A/analysis.md").read_text(encoding="utf-8"))

                # Cross-workspace transfer uses the actual accepted publications.
                destination = root / "portable-local"
                data = library_transfer.export_package(root, "workspace")
                package = library_transfer.read_package(data)
                plan = library_transfer.plan_import(destination, package)
                self.assertFalse(plan.conflicts)
                decisions, _ = library_transfer.assess_import(destination, plan, no_model)
                result = library_transfer.import_package(destination, plan, decisions)
                self.assertEqual(result["new_sources"], 2)
                self.assertEqual(result["new_projects"], 1)
                self.assertEqual(projects.restore_project(destination, project), state)
                imported = projects.folder_for(destination, project)
                self.assertEqual(projects.read_selection(destination, project, run), verified)
                self.assertEqual(document._reuse(imported, run, "S", task, historical=True)["status"], "provisional")
                self.assertEqual(analyze.verify(imported, "A")["status"], "provisional")
                for path in ("output/S/synthesis.md", "output/S/synthesis.html", "output/S/duplicate-notices.md",
                             "output/A/analysis.md", "output/A/analysis.html"):
                    self.assertEqual((imported / path).read_bytes(), (work / path).read_bytes())
                with closing(storage.open_library(destination / "research.db")) as local:
                    self.assertEqual(len(storage.current_atoms(local)), 8)
                    self.assertEqual(local.execute("PRAGMA foreign_key_check").fetchall(), [])
                    head = library_changes.head(local)
                retry = library_transfer.plan_import(destination, package)
                self.assertFalse(retry.conflicts)
                self.assertEqual(retry.counts["new_versions"], 0)
                library_transfer.import_package(destination, retry, {})
                with closing(storage.open_library(destination / "research.db")) as local:
                    self.assertEqual(library_changes.head(local), head)
                continued = projects.create(destination, "继续研究", "Tourism views")
                _, local_verified = projects.select(destination, continued, {"query":"tourism"}, "Tourism views", select_model)
                self.assertEqual(local_verified[2], verified[2])


if __name__ == "__main__":
    unittest.main()
