"""Local shared catalog entrypoints, without changing historical project data."""
from contextlib import closing
import json
import os
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from research_app import library_projects, storage
from research_app import jobs as jobs_mod
from research_app import chatgpt, claude
from research_core import analyze, common
from research_app import host, library_ingest
from research_app.stages.synthesis import pipeline as pipeline_mod
from research_app.stages.synthesis import collaboration as collaboration_mod
from research_app import projects as projects_mod
import streamlit as st
from streamlit.testing.v1 import AppTest
from ui_fixture import LoggedInSubscriptions

# The UI protects project keys with DPAPI on Windows and RESEARCH_LOCAL_KEY elsewhere; store them the same way.
UI_SECRET = None if sys.platform == "win32" else "fixture-secret"


def run_inline(worker, folder, work):
    """Run the background job inside the click so AppTest sees its saved result deterministically."""
    work(progress=jobs_mod.JobProgress())


class SharedCatalogUI(LoggedInSubscriptions):
    def test_search_reads_shared_atoms_without_touching_unrelated_files(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            root = Path(scratch)
            old = root / "old-project.json"
            old.write_text("untouched", encoding="utf-8")
            with closing(storage.open_library(root/"unified"/"research.db")) as db, storage.transaction(db):
                storage.add_source(db, "source", "digest", "sources/report.txt",
                    {"bibliography": {"title": {"value": "石油报告"}}})
                atom = {"source_id": "source", "claim_id": "claim", "source": "sources/report.txt",
                        "summary": "石油经济增长", "quote": "石油经济增长", "information_type": "事实事件"}
                version = storage.put_atom(db, "digest", atom)
                db.execute("INSERT INTO increments VALUES (?,?)",
                           (version, storage.encode({"relation": "new", "increment": "增长"})))
                row = storage.put_atom(db, "digest", dict(atom, claim_id="table", summary="房地产业增速",
                                                          quote="| 房地产业 | -2.5% | 5.4% |"))
                db.execute("INSERT INTO increments VALUES (?,?)",
                           (row, storage.encode({"relation": "new", "increment": "增速"})))
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            self.assertFalse(ui.exception)
            next(w for w in ui.text_input if w.label == "搜索信息").set_value("房地产").run()
            # A quoted table row is shown through the shared display_quote, never as raw Markdown pipes.
            self.assertEqual(ui.dataframe[0].value.iloc[0]["原文"], "房地产业；-2.5%；5.4%")
            next(w for w in ui.text_input if w.label == "搜索信息").set_value("石油").run()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.dataframe[0].value.iloc[0]["信息"], "石油经济增长")
            self.assertEqual(ui.dataframe[0].value.iloc[0]["信息关系"], "新增")
            self.assertEqual([b.label for b in ui.button if b.proto.type == "primary"], ["添加资料"])
            self.assertEqual([b.label for b in ui.sidebar.button], ["研究项目", "共享资料库"])
            self.assertEqual([tab.label for tab in ui.tabs], ["信息检索", "资料管理"])
            category = next(w for w in ui.selectbox if w.label == "信息分类")
            self.assertEqual(category.options, ["事实事件"])
            self.assertEqual(category.proto.placeholder, "信息分类")
            self.assertIsNone(category.value)
            self.assertEqual(json.loads(ui.dataframe[0].proto.columns)["原文"]["width"], 240)
            self.assertIn("第 1 / 1 页 · 共 2 条信息", [row.value for row in ui.caption])
            self.assertTrue(next(b for b in ui.button if b.label == "下一页").disabled)
            self.assertFalse(any(b.label == "修订内容" for b in ui.button))
            ui.session_state[ui.dataframe[0].key] = {"selection": {"rows": [0]}}
            ui.run()
            self.assertTrue(any(b.label == "修订内容" for b in ui.button))
            self.assertFalse(ui.form)
            next(b for b in ui.button if b.label == "修订内容").click().run()
            self.assertEqual([w.label for w in ui.text_area], ["信息摘要"])
            self.assertFalse(any(w.label == "撤回依据" for w in ui.text_input))
            next(b for b in ui.button if b.label == "撤回此信息").click().run()
            self.assertFalse(ui.text_area)
            self.assertTrue(any(w.label == "撤回依据" for w in ui.text_input))
            next(b for b in ui.button if b.label == "核验").click().run()
            self.assertEqual([w.label for w in ui.text_area], ["核验依据"])
            next(b for b in ui.button if b.label == "同源记录").click().run()
            self.assertEqual([w.label for w in ui.text_area], ["同源判断依据"])
            ui.session_state["library-view"] = "资料管理"
            ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.dataframe[0].value.iloc[0]["资料名称"], "石油报告")
            self.assertFalse(ui.selectbox)
            ui.session_state[ui.dataframe[0].key] = {"selection": {"rows": [0]}}
            ui.run()
            self.assertTrue(any(b.label == "停用资料" for b in ui.button))
            self.assertNotIn("已启用", [row.value for row in ui.caption])
            next(w for w in ui.checkbox if w.label.startswith("确认改变启用状态")).check()
            next(b for b in ui.button if b.label == "停用资料").click().run()
            self.assertEqual([row.value for row in ui.toast], ["已保存。"])
            ui.session_state[ui.dataframe[0].key] = {"selection": {"rows": [0]}}
            ui.run()
            next(w for w in ui.checkbox if w.label.startswith("确认改变启用状态")).check()
            next(b for b in ui.button if b.label == "重新启用资料").click().run()
            ui.session_state["library-view"] = "信息检索"
            ui.run()
            next(w for w in ui.text_input if w.label == "搜索信息").set_value("经济").run()
            self.assertEqual(ui.session_state["library-page"], 1)
            self.assertTrue(ui.dataframe)
            next(w for w in ui.selectbox if w.label == "信息关系").set_value("update").run()
            self.assertFalse(ui.dataframe)
            self.assertEqual(old.read_text(encoding="utf-8"), "untouched")

    def test_empty_library_shows_only_the_intake_prompt_named_like_its_button(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            self.assertFalse(ui.exception)
            # No search, filter or page controls before anything was committed.
            self.assertFalse(ui.text_input)
            self.assertFalse(ui.selectbox)
            self.assertFalse(ui.number_input)
            self.assertIn("请点击上方「添加资料」", ui.info[0].value)
            from research_app import library_ingest
            with patch.object(host, "model", return_value={"fields": {}}):
                library_ingest.initialize_batch(Path(scratch)/"unified", [("first.txt", "石油".encode())],
                                                provider="deepseek", api_key="fixture-key", credential_secret=UI_SECRET)
            ui.run()
            self.assertEqual(ui.button(key="nav-shared-intake").label, "继续处理资料")
            self.assertIn("请点击上方「继续处理资料」", ui.info[0].value)
            ui.session_state["library-view"] = "资料管理"
            ui.run()
            self.assertIn("请点击上方「继续处理资料」", ui.info[0].value)

    def test_empty_library_project_offers_add_material_in_the_prompt(self):
        from research_app import library_projects
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            root = Path(scratch) / "unified"
            root.mkdir(parents=True)
            pid = library_projects.create(root, "空库项目", "研究问题", provider="deepseek")
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py"))
            ui.session_state["route"] = "shared-project/" + pid
            ui.run()
            self.assertFalse(ui.exception)
            self.assertIn("请先添加资料", ui.info[0].value)
            add = ui.button(key="project-empty-add-material")
            self.assertEqual((add.label, add.proto.type), ("添加资料", "primary"))
            add.click().run()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.session_state["route"], "shared-intake")
            self.assertEqual(ui.session_state["library_return_project"], pid)

    def test_search_pages_show_total_and_reset_after_filter_change(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            root = Path(scratch) / "unified"
            with closing(storage.open_library(root / "research.db")) as db, storage.transaction(db):
                storage.add_source(db, "source", "digest", "sources/report.txt", {})
                for index in range(101):
                    storage.put_atom(db, "digest", {
                        "source_id": "source", "source": "sources/report.txt", "claim_id": f"claim-{index:03d}",
                        "summary": f"观测 {index}", "quote": f"观测 {index}", "information_type": "事实事件"})
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            self.assertIn("第 1 / 2 页 · 共 101 条信息", [row.value for row in ui.caption])
            next(b for b in ui.button if b.label == "下一页").click().run()
            self.assertIn("第 2 / 2 页 · 共 101 条信息", [row.value for row in ui.caption])
            self.assertEqual(len(ui.dataframe[0].value), 1)
            nodes = list(ui.get_by_key("shared-catalog"))
            self.assertLess(nodes.index(ui.dataframe[0]), nodes.index(ui.get_by_key("library-pagination")))
            next(w for w in ui.text_input if w.label == "搜索信息").set_value("观测 1").run()
            self.assertEqual(ui.session_state["library-page"], 1)
            self.assertFalse(ui.exception)

    def test_public_search_without_the_confirmation_says_what_is_missing(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "shared-intake"
            ui.run()
            next(w for w in ui.text_input if w.label.startswith("公开搜索词")).input("阿联酋经济")
            next(b for b in ui.button if b.label == "搜索公开资料").click().run()
            self.assertFalse(ui.exception)
            self.assertIn("请先勾选「确认仅发送上述公开搜索词」。", [row.value for row in ui.warning])

    def test_scope_with_no_match_cannot_be_submitted_and_offers_stored_values(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            with closing(storage.open_library(Path(scratch) / "unified" / "research.db")) as db, storage.transaction(db):
                storage.add_source(db, "source", "digest", "sources/report.txt", {})
                storage.put_atom(db, "digest", {"source_id": "source", "claim_id": "claim", "id": "E1",
                    "source": "sources/report.txt", "summary": "石油经济增长", "quote": "石油经济增长",
                    "information_type": "事实事件", "reference_period": "2026年", "location": "line 1", "chunk_id": "C1"})
            ui, _ = self.shared_project(scratch)
            select = lambda label: next(w for w in ui.selectbox if w.label == label)
            self.assertEqual(select("限定信息分类").options, ["全部", "事实事件"])
            self.assertEqual(select("限定数据期间").options, ["全部", "2026年"])
            start = lambda: next(b for b in ui.button if b.label == "开始查找相关信息")
            self.assertFalse(start().disabled)
            next(w for w in ui.text_input if w.label == "限定关键词").set_value("旅游").run()
            self.assertTrue(start().disabled)
            self.assertTrue(any("没有匹配的信息" in row.value for row in ui.markdown))

    def test_skipped_duplicates_stay_visible_in_the_new_batch(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}), \
                patch.object(host, "model", return_value={"fields": {}}):
            credentials = Path(scratch) / "unified" / ".credentials"
            credentials.mkdir(parents=True)
            projects_mod.save_project_key(credentials, "fixture-key", UI_SECRET)
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "shared-intake"
            ui.session_state["new-ai-provider"] = "deepseek"
            ui.run()
            ui.file_uploader[0].upload("report.txt", b"same report", "text/plain")
            ui.file_uploader[0].upload("copy.txt", b"same report", "text/plain").run()
            next(b for b in ui.button if b.label == "开始处理").click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(ui.session_state["route"].startswith("intake/"))
            for _ in range(2):
                self.assertIn("已跳过重复资料：copy.txt", [row.value for row in ui.warning])
                ui.run()

    def test_failed_initialization_stops_the_running_timer(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}), \
                patch.object(claude, "check_login", return_value=("fixture", {})), \
                patch.object(library_ingest, "initialize_batch", side_effect=ValueError("资料无法读取")):
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "shared-intake"
            ui.session_state["new-ai-provider"] = "claude"
            ui.run()
            ui.file_uploader[0].upload("report.txt", b"report", "text/plain").run()
            next(b for b in ui.button if b.label == "开始处理").click().run()
            self.assertFalse(ui.exception)
            # The caption replaced the live timer element, so nothing keeps counting.
            self.assertTrue(any(row.value.startswith("已用时 ") for row in ui.caption))

    def test_web_tab_prefills_url_and_ignores_the_file_upload(self):
        from research_app import library_ingest

        lead = {"title": "公开资料", "url": "https://example.org/report", "reason": "示例搜索结果"}
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}), \
                patch.object(claude, "check_login", return_value=("fixture", {})), \
                patch.object(library_ingest, "initialize_web_batch", return_value=(None, [])) as web, \
                patch.object(library_ingest, "initialize_batch") as upload:
            credentials = Path(scratch) / "unified" / ".credentials"
            credentials.mkdir(parents=True)
            projects_mod.save_project_key(credentials, "fixture-key", UI_SECRET)
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "shared-intake"
            ui.session_state["public_leads"] = [lead]
            ui.run()
            settings = next(panel for panel in ui.expander if panel.key == "intake-ai-settings")
            self.assertFalse(settings.proto.expanded)
            self.assertFalse(any(button.label == "开始处理" for button in settings.button))
            # The submit bar sits below the AI panel and shows errors right above its button.
            submit_bar = ui.get_by_key("intake-submit")
            self.assertEqual([b.label for b in submit_bar.button], ["开始处理"])
            self.assertFalse(submit_bar.error)
            next(b for b in ui.button if b.label == "开始处理").click().run()
            self.assertTrue(ui.get_by_key("intake-submit").error)
            upload.assert_not_called()
            ui.file_uploader[0].upload("report.txt", b"local report", "text/plain").run()
            ui.session_state["intake-source"] = "公开网页"
            ui.run()
            ui.checkbox(key="intake-url-approved").check().run()
            ui.button(key="public-lead-0").click().run()
            self.assertEqual(ui.text_input(key="intake-url").value, lead["url"])
            self.assertFalse(ui.checkbox(key="intake-url-approved").value)
            next(b for b in ui.button if b.label == "开始处理").click().run()
            self.assertIn("请先确认获取该公开网页。", [notice.value for notice in ui.get_by_key("intake-submit").error])
            web.assert_not_called()
            ui.checkbox(key="intake-url-approved").check()
            next(b for b in ui.button if b.label == "开始处理").click().run()
            web.assert_called_once()
            self.assertEqual(web.call_args.args[1], lead["url"])
            upload.assert_not_called()

    def test_discard_requires_confirmation_and_running_batch_can_return(self):
        from research_app import library_ingest

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}), \
                patch.object(jobs_mod.BackgroundWorker, "submit"), \
                patch.object(host, "model", return_value={"fields": {}}):
            root = Path(scratch) / "unified"
            folder, _ = library_ingest.initialize_batch(
                root, [("report.txt", b"Report")], provider="deepseek",
                api_key="fixture-key", credential_secret=UI_SECRET)
            ready = projects_mod.read_project(folder)
            projects_mod.save(folder / "state.json", dict(ready, phase="retrieve_queued"))
            route = "intake/" + folder.name
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = route
            ui.run()
            navigation = ui.get_by_key("intake-navigation")
            self.assertEqual([b.label for b in navigation.button], ["← 共享资料库", "放弃本批"])
            self.assertTrue(navigation.button[1].disabled)
            navigation.button[0].click().run()
            self.assertEqual(ui.session_state["route"], "shared-library")
            self.assertEqual(projects_mod.read_project(folder)["phase"], "retrieve_queued")
            projects_mod.save(folder / "state.json", ready)
            ui.button(key="nav-shared-intake").click().run()
            next(b for b in ui.button if b.label == "放弃本批").click().run()
            self.assertTrue(folder.exists())
            next(b for b in ui.button if b.label == "取消").click().run()
            self.assertTrue(folder.exists())
            next(b for b in ui.button if b.label == "放弃本批").click().run()
            next(b for b in ui.button if b.label == "确认放弃本批").click().run()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.session_state["route"], "shared-library")
            self.assertFalse(folder.exists())

    def test_new_project_entry_and_effort_labels_match_across_pages(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py")).run()
            self.assertEqual(ui.button(key="nav-new").label, "新建研究项目")
            self.assertFalse(any(field.label == "搜索项目" for field in ui.text_input))
            self.assertIn("「新建研究项目」", ui.info[0].value)
            ui.button(key="nav-new").click().run()
            self.assertIn("新建研究项目", [heading.value for heading in ui.header])
            self.assertEqual(ui.selectbox(key="shared-project-provider").value, "chatgpt")
            self.assertEqual(ui.selectbox(key="shared-project-chatgpt-model").value, "gpt-6.2-sol")
            self.assertEqual(ui.selectbox(key="shared-project-chatgpt-effort").value, "medium")
            self.assertEqual(ui.selectbox(key="shared-project-chatgpt-effort").options,
                             ["低", "中", "高", "很高", "最高"])
            ui.selectbox(key="shared-project-chatgpt-model").set_value("gpt-6.1-terra").run()
            self.assertEqual(ui.selectbox(key="shared-project-chatgpt-model").value, "gpt-6.1-terra")
            ui.selectbox(key="shared-project-provider").set_value("claude").run()
            self.assertEqual(ui.selectbox(key="shared-project-claude-model").value, "claude-sonnet-5-6")
            ui.selectbox(key="shared-project-provider").set_value("deepseek").run()
            project = ui.selectbox(key="shared-project-deepseek-effort")
            self.assertEqual(project.value, "none")
            self.assertEqual(ui.selectbox(key="shared-project-deepseek-model").value, "deepseek-flash")
            self.assertEqual(project.options, ["关闭", "低", "高", "最高"])
            ui.button(key="nav-shared-library").click().run()
            ui.button(key="nav-shared-intake").click().run()
            self.assertEqual(ui.selectbox(key="new-ai-provider").value, "chatgpt")
            self.assertEqual(ui.selectbox(key="new-ai-chatgpt-model").value, "gpt-6.2-sol")
            self.assertEqual(ui.selectbox(key="new-ai-chatgpt-effort").value, "medium")
            ui.selectbox(key="new-ai-provider").set_value("deepseek").run()
            self.assertEqual(ui.selectbox(key="new-ai-deepseek-model").value, "deepseek-flash")
            self.assertEqual(ui.selectbox(key="new-ai-deepseek-effort").value, "none")
            self.assertEqual(ui.selectbox(key="new-ai-deepseek-effort").options, project.options)

    def test_project_chatgpt_connection_is_compact_after_login(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            root = Path(scratch) / "unified"
            pid = library_projects.create(root, "增长研究", "哪些因素推动增长？", provider="chatgpt")
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "shared-project/" + pid
            with patch.object(chatgpt, "check_login", side_effect=ValueError("请在浏览器完成登录。")):
                ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(ui.button(key="chatgpt-login-shared-" + pid))
            # Only the box needed now: the login warning, not the quota note.
            self.assertTrue(any("请在浏览器完成登录" in row.value for row in ui.warning))
            self.assertFalse(any("订阅额度" in row.value for row in ui.info))
            with patch.object(chatgpt, "check_login", return_value=("fixture", {})):
                ui.button(key="chatgpt-check-shared-" + pid).click().run()
            self.assertFalse(ui.exception)
            self.assertEqual([row.value for row in ui.toast], ["ChatGPT 登录已确认。"])
            self.assertFalse(any("ChatGPT 登录" in button.label for button in ui.button))
            self.assertFalse(any("订阅额度" in row.value for row in ui.info))
            # A connected project hides its connection row entirely.
            self.assertFalse(any("gpt-6.1-terra" in row.value for row in ui.markdown))

    def test_project_page_probes_chatgpt_login_once_within_ttl(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            root = Path(scratch) / "unified"
            pid = library_projects.create(root, "增长研究", "哪些因素推动增长？", provider="chatgpt")
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "shared-project/" + pid
            with patch.object(chatgpt, "check_login", return_value=("fixture", {})) as login:
                ui.run()
                ui.run()
                ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual(login.call_count, 1)

    def test_idle_project_page_switches_the_ai_service_for_later_runs(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}), \
                patch.object(chatgpt, "check_login", return_value=("fixture", {})), \
                patch.object(claude, "check_login", return_value=("fixture", {})):
            st.cache_data.clear()
            root = Path(scratch) / "unified"
            pid = library_projects.create(root, "增长研究", "哪些因素推动增长？", provider="chatgpt")
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "shared-project/" + pid
            ui.run()

            def panel():
                return next(row for row in ui.expander if row.key == "project-page-ai-" + pid)

            def stored():
                with closing(storage.open_library(root / "research.db")) as db:
                    state = library_projects.read_state(db, pid)
                return state["provider"], state["ai_settings"]

            def choose(label, value):
                next(box for box in ui.selectbox if box.label == label).set_value(value).run()
                self.assertFalse(ui.exception)

            self.assertIn("OpenAI · ChatGPT 订阅 · gpt-6.2-sol · 推理强度 中　更改", panel().label)
            self.assertFalse(panel().proto.expanded)
            choose("AI 服务", "claude")
            self.assertEqual(stored(), ("claude", projects_mod.resolve_ai_settings("claude")))
            self.assertIn("claude-sonnet-5-6", panel().label)
            choose("推理强度", "low")
            self.assertEqual(stored()[1]["reasoning_effort"], "low")
            self.assertEqual(next(box for box in ui.selectbox if box.label == "推理强度").value, "low")

    def test_existing_project_keeps_explicit_previous_model(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}), \
                patch.object(chatgpt, "check_login", return_value=("fixture", {})):
            root = Path(scratch) / "unified"
            settings = {"model_name": "gpt-6.1-terra", "reasoning_effort": "high"}
            pid = library_projects.create(root, "已有项目", "研究问题", provider="chatgpt", ai_settings=settings)
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "shared-project/" + pid
            ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual(next(box for box in ui.selectbox if box.label == "AI 模型").value, "gpt-6.1-terra")
            with closing(storage.open_library(root / "research.db")) as db:
                self.assertEqual(library_projects.read_state(db, pid)["ai_settings"], settings)

    def test_intake_is_independent_of_project(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            ui.button(key="nav-shared-intake").click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(ui.file_uploader)
            self.assertFalse(any(w.label == "项目名称" for w in ui.text_input))
            ui.selectbox(key="new-ai-provider").set_value("deepseek").run()
            next(b for b in ui.button if b.label == "开始处理").click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(any("API Key" in e.value for e in ui.error))
            with closing(storage.open_library(Path(scratch)/"unified"/"research.db")) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM projects").fetchone(), (0,))

    def test_project_can_add_material_and_return_without_reselecting(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            root = Path(scratch) / "unified"
            pid = library_projects.create(root, "研究", "能源")
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py")).run()
            ui.button(key="shared-open-"+pid).click().run()
            ui.button(key="project-add-material").click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(ui.file_uploader)
            next(b for b in ui.button if b.label == "← 共享资料库").click().run()
            next(b for b in ui.button if b.label == "返回原研究项目").click().run()
            self.assertEqual(ui.session_state["route"], "shared-project/"+pid)
            self.assertFalse(ui.exception)
            with closing(storage.open_library(root/"research.db")) as db:
                state = library_projects.read_state(db, pid)
                self.assertEqual(state["phase"], "new")
                self.assertNotIn("catalog_run", state)

    def test_cloud_session_cannot_open_shared_local_library(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "0"}):
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py"))
            ui.session_state["route"] = "shared-library"
            ui.run()
            self.assertFalse(ui.exception)
            self.assertFalse((Path(scratch)/"unified"/"research.db").exists())
            self.assertTrue(any(b.key == "nav-shared-library" for b in ui.button))
            workspace = ui.session_state["temporary-workspace"]
            self.addCleanup(workspace.close)
            self.assertNotEqual(workspace.root, Path(scratch) / "unified")


    def test_intake_uses_existing_review_and_publishes_to_shared_library(self):
        from research_app import library_ingest
        from test_synthesize import retrieval
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            root = Path(scratch) / "unified"
            with patch.object(host, "model", return_value={"fields": {}}):
                folder, _ = library_ingest.initialize_batch(root, [
                    ("first.txt", "机构A预计2026年石油GDP增长6.5%。".encode())],
                    provider="deepseek", api_key="fixture-key", credential_secret=UI_SECRET)
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            self.assertEqual(ui.button(key="nav-shared-intake").label, "继续处理资料")
            ui.button(key="nav-shared-intake").click().run()
            self.assertFalse(ui.exception)
            # The only open batch opens directly instead of through a one-item chooser.
            self.assertEqual(ui.session_state["route"], "intake/" + folder.name)
            self.assertTrue(any(b.label == "开始提取" for b in ui.button))
            self.assertFalse(any(b.label == "添加资料" for b in ui.button))
            # Empty metadata is explained instead of shown as silently blank fields.
            notice = next(row for row in ui.caption if row.value.startswith("未识别到出版信息"))
            self.assertIn("不会编造", notice.proto.help)
            self.assertNotIn("原文位置", [widget.label for widget in ui.selectbox])
            retrieval(folder, "fixture")
            state = projects_mod.read_project(folder)
            source = state["sources"][0]["source"]
            state["books"][source]["fields"]["title"] = dict(value="石油预测笔记", status="人工修订", source="研究者录入")
            state.update(phase="evidence_review", catalog_run="fixture-catalog")
            projects_mod.save(folder/"state.json", state)
            ui.run()
            self.assertIn("新增 / 补充 / 重复数量将在入库时计算。", [row.value for row in ui.caption])
            self.assertEqual([b.label for b in ui.button if b.proto.type == "primary"], ["确认入库"])
            actions = ui.get_by_key("intake-publish-actions")
            self.assertEqual([p.proto.popover.label for p in actions.get("popover")], ["下载"])
            self.assertEqual([b.proto.label for b in actions.get("download_button")], ["下载 Markdown", "下载 PDF"])
            self.assertEqual([b.label for b in actions.button], ["确认入库"])
            # The review table names the bibliography title, never the internal sources/<batch>/ path.
            self.assertEqual(set(ui.dataframe[0].value["来源"]), {"石油预测笔记"})
            with patch.object(jobs_mod, "job_generator", return_value=lambda p,x: {
                eid: dict(relation="pending", related_ids=[], increment="", reason="模拟")
                for eid in x["targets"]}), patch.object(jobs_mod.BackgroundWorker, "submit", run_inline):
                next(b for b in ui.button if b.label == "确认入库").click().run()
            self.assertFalse(ui.exception)
            with closing(storage.open_library(root/"research.db")) as db:
                self.assertEqual(len(storage.current_atoms(db)), 1)
                self.assertEqual(db.execute("SELECT count(*) FROM projects").fetchone()[0], 0)
            self.assertEqual(ui.session_state["route"], "shared-library")
            banner = ui.get_by_key("completed-intake-banner")
            self.assertTrue(any("资料已成功入库" in row.value for row in banner.markdown))
            self.assertEqual([row.value for row in banner.caption], ["新增 1 条 · 补充 0 条 · 重复 0 条"])
            self.assertIn("1 份资料 · 1 条信息", [row.value for row in ui.caption])
            self.assertFalse(ui.metric)
            with closing(storage.open_library(root / "research.db")) as db, storage.transaction(db):
                db.execute("UPDATE increments SET payload=json_set(payload,'$.relation','pending')")
            ui.run()
            banner = ui.get_by_key("completed-intake-banner")
            captions = [row.value for row in banner.caption]
            self.assertEqual(captions[0], "新增 0 条 · 补充 0 条 · 重复 0 条 · 待判断 1 条")
            self.assertEqual(len(captions), 2)
            self.assertIn("不阻塞", captions[1])
            ui.button(key="close-intake-result").click().run()
            self.assertNotIn("completed_intake", ui.session_state)
            self.assertEqual(ui.session_state["library-view"], "信息检索")
            self.assertFalse(folder.exists())
            self.assertFalse((root / "sources").exists())
            self.assertFalse(any(b.label == "下载原件" for b in ui.button))


    def test_confirm_import_shows_job_progress_and_blocks_repeated_submission(self):
        from research_app import library_ingest, library_publish
        from test_synthesize import retrieval
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            root = Path(scratch) / "unified"
            with patch.object(host, "model", return_value={"fields": {}}):
                folder, _ = library_ingest.initialize_batch(root, [
                    ("first.txt", "机构A预计2026年石油GDP增长6.5%。".encode())],
                    provider="deepseek", api_key="fixture-key", credential_secret=UI_SECRET)
            retrieval(folder, "fixture")
            state = projects_mod.read_project(folder)
            state.update(phase="evidence_review", catalog_run="fixture-catalog")
            projects_mod.save(folder / "state.json", state)
            library_publish._save(folder, dict(
                identity=library_publish.identity(folder, state, None), sources=None, status="busy",
                stage="assess", done=120, total=618, requests=31, error=None,
                started=library_publish.time() - 95, updated=library_publish.time()))
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py"))
            with patch.object(jobs_mod.BackgroundWorker, "submit", lambda *_: None):
                ui.session_state["route"] = "intake/" + folder.name
                ui.run(timeout=30)
            self.assertFalse(ui.exception)
            # A conflicting writer or an interrupted job reads as in progress, never as a failure box.
            self.assertFalse(ui.error)
            self.assertTrue(any("正在入库" in row.value for row in ui.info))
            bar = ui.get("progress")[0].proto
            self.assertEqual((bar.value, bar.text), (19, "已判断 120 / 618 条信息 · 已发出 31 次 AI 请求"))
            self.assertTrue(any("已运行 1 分" in row.value for row in ui.caption))
            self.assertTrue(next(b for b in ui.button if b.label == "确认入库").disabled)

    def test_interrupted_job_without_deepseek_key_offers_key_entry_and_retry(self):
        from research_app import library_ingest, library_publish
        from test_synthesize import retrieval
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            root = Path(scratch) / "unified"
            with patch.object(host, "model", return_value={"fields": {}}):
                folder, _ = library_ingest.initialize_batch(root, [
                    ("first.txt", "机构A预计2026年石油GDP增长6.5%。".encode())],
                    provider="deepseek", api_key="fixture-key", credential_secret=UI_SECRET)
            retrieval(folder, "fixture")
            state = projects_mod.read_project(folder)
            state.update(phase="evidence_review", catalog_run="fixture-catalog")
            projects_mod.save(folder / "state.json", state)
            library_publish._save(folder, dict(
                identity=library_publish.identity(folder, state, None), sources=None, status="running",
                stage="assess", done=5, total=9, requests=2, error=None,
                started=library_publish.time() - 60, updated=library_publish.time() - 50))
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py"))
            submitted = []
            with patch.object(jobs_mod.BackgroundWorker, "submit", lambda *args: submitted.append(args)),                     patch.object(projects_mod, "read_project_key", return_value=None):
                ui.session_state["route"] = "intake/" + folder.name
                ui.run(timeout=30)
                self.assertFalse(ui.exception)
                self.assertEqual(submitted, [])
                self.assertFalse(ui.get("progress"))
                self.assertTrue(any("被中断" in row.value and "DeepSeek API Key" in row.value for row in ui.warning))
                self.assertFalse(any("正在入库" in row.value for row in ui.info))
                self.assertEqual({b.label for b in ui.button} >= {"输入 DeepSeek API Key", "重试入库"}, True)
                self.assertNotIn("fixture-key", json.dumps(library_publish.read(folder)))
                next(b for b in ui.button if b.label == "重试入库").click().run(timeout=30)
                self.assertFalse(ui.exception)
                self.assertEqual(submitted, [])  # still no key: the retry opens the key dialog instead of starting

    def test_shared_project_creation_and_selection_need_no_project_upload(self):
        from research_app import library_ingest
        from test_synthesize import retrieval
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}), \
                patch.object(jobs_mod.BackgroundWorker, "submit", run_inline):
            root = Path(scratch) / "unified"
            with patch.object(host, "model", return_value={"fields": {}}):
                batch, _ = library_ingest.initialize_batch(root, [
                    ("first.txt", "机构A预计2026年石油GDP增长6.5%。".encode()),
                    ("second.txt", "机构B公布旅游数据。".encode())],
                    provider="deepseek", api_key="fixture-key", credential_secret=UI_SECRET)
            retrieval(batch, "fixture")
            state = projects_mod.read_project(batch)
            state.update(phase="evidence_review", catalog_run="fixture-catalog")
            projects_mod.save(batch/"state.json", state)
            library_ingest.publish_batch(root, batch, lambda prompt, payload: {
                eid: dict(relation="pending", related_ids=[], increment="", reason="合成资料待判断")
                for eid in payload["targets"]
            })
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py")).run()
            ui.button(key="nav-new").click().run()
            self.assertFalse(ui.file_uploader)
            next(w for w in ui.text_input if w.label == "项目名称").set_value("石油研究")
            next(w for w in ui.text_area if w.label == "研究问题").set_value("石油GDP")
            ui.selectbox(key="shared-project-provider").set_value("chatgpt").run()
            self.assertEqual(next(w for w in ui.text_input if w.label == "项目名称").value, "石油研究")
            self.assertEqual(next(w for w in ui.text_area if w.label == "研究问题").value, "石油GDP")
            ui.selectbox(key="shared-project-provider").set_value("deepseek").run()
            with patch.object(host, "model", side_effect=AssertionError("creation must not call AI")):
                next(b for b in ui.button if b.label == "创建研究项目").click().run()
            self.assertFalse(ui.exception)
            with closing(storage.open_library(root/"research.db")) as db:
                pid = library_projects.list_projects(db)[0]["id"]
            folder = library_projects.folder_for(root, pid)
            projects_mod.save_project_key(folder, "fixture-key", UI_SECRET)
            def model(prompt, payload):
                from selection_fixture import select
                return select(payload, lambda row: dict(
                    role="direct" if "石油" in row["summary"] else "exclude",
                    reason="直接回答研究问题" if "石油" in row["summary"] else "旅游数据与研究问题无关"))
            self.assertFalse(any(w.label == "确认研究范围" for w in ui.checkbox))
            start = "开始查找相关信息"
            with patch.object(library_projects, "queue_selection", wraps=library_projects.queue_selection) as queue, \
                    patch.object(jobs_mod, "job_generator", return_value=model), \
                    patch.object(host, "balance_available", return_value=True):
                # No limited scope: submit directly, without the scope dialog.
                next(b for b in ui.button if b.label == start).click().run()
                self.assertFalse(ui.exception)
                self.assertFalse(any(b.key == "project-scope-confirm" for b in ui.button))
                queue.assert_called_once()
            self.assertFalse(ui.exception)
            with closing(storage.open_library(root/"research.db")) as db:
                state = library_projects.read_state(db, pid)
                self.assertEqual(state["phase"], "evidence_review")
                self.assertEqual(len(storage.selected_atoms(db, pid, state["catalog_run"])), 1)
                plan, _, _, _ = library_projects.read_selection(root, pid, state["catalog_run"])
                self.assertEqual(plan["scope"], {})
            self.assertFalse(any(field.label == "搜索信息" for field in ui.text_input))
            popovers = {panel.proto.popover.label: panel for panel in ui.get("popover")}
            self.assertFalse({"与其他选取比较", "核心预测覆盖表"} & popovers.keys())
            table = ui.dataframe[0]
            self.assertEqual(list(table.value.columns), ["标记", "信息", "分类", "来源"])
            self.assertFalse(any(row.value == "原文" for row in ui.caption))
            ui.session_state[table.key] = {"selection": {"rows": [0]}}
            ui.run()
            self.assertEqual(list(ui.dataframe[0].value.columns), ["标记", "信息", "分类", "来源"])
            self.assertTrue(any(row.value == "原文" for row in ui.caption))
            self.assertTrue(ui.text)
            popovers = {panel.proto.popover.label: panel for panel in ui.get("popover")}
            more = popovers["更多"]
            # Download sits beside "下一步" like the other pages; "更多" keeps only management actions.
            self.assertEqual([b.proto.label for b in popovers["下载"].get("download_button")],
                             ["下载 Markdown", "下载 PDF", "下载研究数据 ZIP"])
            self.assertFalse(more.get("download_button"))
            self.assertEqual([panel.proto.popover.label for panel in ui.get("popover")
                              if panel.proto.popover.label in {"下载", "更多"}], ["下载", "更多"])
            self.assertFalse([panel.proto.popover.label for panel in ui.get("popover") if panel.proto.popover.type == "tertiary"
                              and panel.proto.popover.label in {"下载", "更多", "本次相关信息"}])
            self.assertEqual([b.label for b in more.button],
                             ["未选入的信息及排除理由", "更新相关信息…", "补充研究资料", "情报分析"])
            # Only the next-step button stays beside the menu; the scope controls wait behind "更新相关信息…".
            self.assertFalse({"补充研究资料", "情报分析", "更新相关信息"} & {b.label for b in ui.button if b not in more.button})
            next(b for b in more.button if b.label == "未选入的信息及排除理由").click().run()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.dataframe[-1].value.iloc[0]["排除理由"], "旅游数据与研究问题无关")
            self.assertEqual([b.label for b in ui.button if b.proto.type == "primary"], ["下一步：信息综合"])
            self.assertFalse((folder/"sources").exists())
            self.assertFalse((folder/"library").exists())
            from test_synthesize import candidate, stubbed_run
            _, _, evidence, _ = library_projects.read_selection(root, pid, state["catalog_run"])
            next(b for b in next(p for p in ui.get("popover") if p.proto.popover.label == "更多").button
                 if b.label == "情报分析").click().run()
            self.assertFalse(ui.exception)
            # No analysis result yet: no orphan source notice.
            self.assertFalse([row.value for row in ui.caption if "来源未独立核查" in row.value])
            self.assert_default_analysis_input(ui, state, state["catalog_run"], None)
            ui.button(key="project-step-button-1").click().run()
            next(b for b in next(p for p in ui.get("popover") if p.proto.popover.label == "更多").button
                 if b.label == "更新相关信息…").click().run()
            # A limited scope opens the confirmation dialog; cancelling submits nothing.
            next(w for w in ui.text_input if w.label == "限定关键词").set_value("石油")
            with patch.object(library_projects, "queue_selection", return_value=dict(phase="evidence_review")) as scoped:
                next(b for b in ui.button if b.label == "更新相关信息").click().run()
                self.assertFalse(ui.exception)
                scoped.assert_not_called()
                ui.button(key="project-scope-cancel").click().run()
                scoped.assert_not_called()
                next(b for b in ui.button if b.label == "更新相关信息").click().run()
                ui.button(key="project-scope-confirm").click().run()
                self.assertEqual(scoped.call_args.args[3], {"query": "石油"})
            self.assertFalse(any(w.label == "限定关键词" for w in ui.text_input))
            next(b for b in ui.button if b.label == "下一步：信息综合").click().run()
            next(w for w in ui.text_area if w.label == "综合目标与用途").set_value("归纳石油GDP预测")
            compiled, markdown = candidate(evidence)
            with patch.object(pipeline_mod, "run", side_effect=stubbed_run(compiled, markdown)), patch.object(
                    jobs_mod, "job_generator", return_value=model):
                next(w for w in ui.button if w.label == "开始综合").click().run()
            self.assertFalse(ui.exception)
            with closing(storage.open_library(root/"research.db")) as db:
                draft = library_projects.read_state(db, pid)
                self.assertEqual(draft["phase"], "draft_review", draft.get("error"))
            self.assertDraftIsReadable(ui, folder, draft["synth_run"], evidence)
            _, work = common.run_paths(folder, draft["synth_run"], "synthesize")
            draft_files = {name: (work / name).read_bytes() for name in ("candidate.json", "candidate.md")}
            next(w for w in ui.button if w.label == "退回修订…").click().run()
            next(w for w in ui.text_area if w.label == "修订意见").set_value("补充本段说明")
            with patch.object(jobs_mod.BackgroundWorker, "submit") as submit:
                next(w for w in ui.button if w.label == "退回修订").click().run()
                submit.assert_not_called()
            self.assertFalse(ui.exception)
            self.assertIn("旧版未分节草稿不支持段落修订，请重新综合", [row.value for row in ui.warning])
            with closing(storage.open_library(root/"research.db")) as db:
                self.assertEqual(library_projects.read_state(db, pid), draft)
            self.assertEqual({name: (work / name).read_bytes() for name in draft_files}, draft_files)
            delivered = next(panel for panel in ui.expander if panel.label == "交付稿预览").markdown[0].value
            next(w for w in ui.button if w.label == "确认交付").click().run()
            self.assertFalse(ui.exception)
            final = (folder / "output" / draft["synth_run"] / "synthesis.md").read_text(encoding="utf-8")
            self.assertEqual(delivered, final.strip())
            with closing(storage.open_library(root/"research.db")) as db:
                done = library_projects.read_state(db, pid)
                self.assertEqual(done["phase"], "published", done.get("error"))
                self.assertEqual(done["synth_run"], draft["synth_run"])
                self.assertEqual(done["retrieve_run"], state["catalog_run"])
            self.assertFalse(any(w.label == "已交付综合" for w in ui.selectbox))
            self.assertTrue(any(w.label == "查看引用" for w in ui.selectbox))
            # Unchanged settings reuse the delivery; the page says so instead of doing nothing.
            with patch.object(pipeline_mod, "run") as rewrite, patch.object(
                    jobs_mod, "job_generator", return_value=model):
                next(w for w in ui.button if w.label == "沿用设置开始综合").click().run()
            rewrite.assert_not_called()
            self.assertFalse(ui.exception)
            self.assertTrue(any("已直接沿用该交付稿" in row.value for row in ui.info))
            self.assertFalse(any(w.label == "引用段落" for w in ui.selectbox))
            conclusion = next(row for row in ui.markdown if "验收结论" in row.value)
            self.assertEqual(conclusion.value, "**验收结论：暂定通过**")
            notices = [row.value for row in ui.caption if "来源未独立核查" in row.value]
            self.assertEqual(notices, ["来源未独立核查"])
            self.assertIn("语义判断由 AI 申报、未经程序验证", conclusion.proto.help)
            for label in ("正文篇幅", "摘要篇幅", "段落 / 论断", "提纲节点", "采用证据",
                          "未采用证据", "重要证据纳入", "重要证据纳入率"):
                self.assertFalse(any(label in row.value for row in ui.caption))
            self.assertFalse(ui.json)
            self.assertFalse(any(row.label == "技术详情" for row in ui.expander))
            self.assertEqual(
                {b.proto.label for b in next(p for p in ui.get("popover") if p.proto.popover.label == "下载")
                 .get("download_button")},
                {"下载 Markdown", "下载 PDF", "下载研究数据 ZIP"})
            labels = [p.proto.popover.label for p in ui.get("popover")]
            self.assertEqual(labels.index("发起新综合") < labels.index("下载") < labels.index("本次相关信息"), True)
            # The published outline is clickable navigation by section, like the draft's.
            outline = ui.radio(key="section-" + done["synth_run"])
            self.assertEqual(outline.label, "逻辑提纲")
            self.assertGreater(len(outline.options), 1)
            body = lambda: " ".join(row.value for row in ui.markdown)
            before = body()
            outline.set_value(len(outline.options) - 1).run()
            self.assertFalse(ui.exception)
            self.assertNotEqual(body(), before)

            from test_analyze import CONTRACT, TASK_A, valid_candidate
            analysis_run = "fixture-analysis"
            analyze.prepare(folder, done["retrieve_run"], done["synth_run"], analysis_run, TASK_A)
            _, research, evidence = analyze.context(folder, analysis_run)
            analyze.write_research(folder, analysis_run,
                                   research | dict(revision=1, proposal=CONTRACT, gaps=["缺少实际产量"]), 0)
            with closing(storage.open_library(root / "research.db")) as db, storage.transaction(db):
                library_projects.save_state(db, pid, done | dict(phase="analysis_review", analysis_run=analysis_run))
            ui.run()
            self.assertFalse(ui.exception)
            self.assertIn("<strong>核心问题</strong>" + CONTRACT["question"] + "</p>",
                          " ".join(row.proto.body for row in ui.get("html")))
            self.assertIn("<strong>信息缺口</strong>缺少实际产量</p>",
                          " ".join(row.proto.body for row in ui.get("html")))
            self.assertEqual([b.label for b in ui.button if b.proto.type == "primary"],
                             ["确认研究契约并执行分析"])
            # Changing the research question is a menu action behind a confirmation dialog.
            menu = next(p for p in ui.get("popover") if any(b.label == "更换研究问题并重新选取相关信息" for b in p.button))
            self.assertEqual(menu.proto.popover.label, "⋯")
            self.assertNotIn("更换研究问题并重新选取相关信息", [b.label for b in ui.button if b not in menu.button])
            menu.button[0].click().run()
            with closing(storage.open_library(root / "research.db")) as db:
                self.assertEqual(library_projects.read_state(db, pid)["phase"], "analysis_review")
            ui.button(key="project-reselect-confirm").click().run()
            self.assertFalse(ui.exception)
            with closing(storage.open_library(root / "research.db")) as db:
                self.assertEqual(library_projects.read_state(db, pid)["phase"], "evidence_review")
            with closing(storage.open_library(root / "research.db")) as db, storage.transaction(db):
                library_projects.save_state(db, pid, done | dict(phase="analysis_review", analysis_run=analysis_run))
            analyze.confirm(folder, analysis_run, 1)
            _, analysis_work = analyze.paths(folder, analysis_run)
            analysis_candidate = valid_candidate(evidence)
            analysis_candidate["judgments"][0]["assumptions"] = ["资料口径可比较"]
            common.write_json(analysis_work / "candidate.json", analysis_candidate)
            analyze.finish(folder, analysis_run)
            with closing(storage.open_library(root / "research.db")) as db, storage.transaction(db):
                library_projects.save_state(db, pid, done | dict(
                    phase="analysis_published", analysis_run=analysis_run,
                    analysis_history=[dict(run=analysis_run, objective=TASK_A["objective"])]))
            ui.run()
            self.assertFalse(ui.exception)
            self.assertFalse(ui.json)
            self.assertIn("开始新的分析", [row.value for row in ui.subheader])
            self.assertIn("<strong>置信度</strong>低 · 仅测试资料", " ".join(row.proto.body for row in ui.get("html")))
            next(b for b in ui.button if b.label == "查看分析方法、假设、证据缺口及审查").click().run()
            readable = " ".join(row.proto.body for row in ui.get("html"))
            for text in ("候选解释", "资料口径可比较", "实际数据", "存在未检验的机制"):
                self.assertIn(text, readable)
            self.assertEqual({b.proto.label for b in ui.get("download_button")},
                             {"下载 Markdown", "下载 PDF", "下载研究数据 ZIP"})
            self.assertEqual([p.proto.popover.label for p in ui.get("popover")], ["⋯", "下载"])
            self.assertEqual([row.value for row in ui.caption if "来源未独立核查" in row.value], ["来源未独立核查"])
            self.assertFalse(ui.checkbox)
            ui.run()
            self.assert_default_analysis_input(ui, done | dict(phase="analysis_published"),
                                               done["retrieve_run"], done["synth_run"])

    def assert_default_analysis_input(self, ui, state, retrieval, synthesis):
        self.assertFalse(any(w.label == "使用已选信息或综合材料" for w in ui.selectbox))
        with patch.object(library_projects, "queue_job", return_value=state) as queue:
            self.assertIn("将使用上述已选信息范围发起分析。", [row.value for row in ui.caption])
            self.assertFalse([row.value for row in ui.markdown if row.value.startswith("使用已交付综合对应") or row.value == "使用当前已选信息。"])
            next(w for w in ui.text_area if w.label == "研究主题或具体研究问题").set_value("")
            next(b for b in ui.button if b.label == "发现分析方向").click().run()
            queue.assert_not_called()
            next(w for w in ui.text_area if w.label == "研究主题或具体研究问题").set_value(state["objective"])
            next(b for b in ui.button if b.label == "发现分析方向").click().run()
            queue.assert_called_once()
            request = queue.call_args.kwargs["analysis_request"]
            self.assertEqual((request["retrieve_run"], request["synthesis_run"]), (retrieval, synthesis))
            self.assertTrue(request["task"]["scope_confirmation"].endswith(retrieval))

    def assertDraftIsReadable(self, ui, folder, run, evidence):
        _, work = common.run_paths(folder, run, "synthesize")
        original = projects_mod.read(work / "candidate.json")
        eid = next(iter(evidence))
        note = (collaboration_mod.OPEN_PREFIX + "P001 note（“A5 型 note 原句 P002”）：claim 2 与 peer_sections 中的判断矛盾；"
                f"A5 修订引入（{eid}）。")
        discarded = "「增长」定向修改未通过程序校验，保留原稿：block:1/P001: unsupported numbers in cited sentence: 9.8"
        # Everything published under 局限与说明 is on screen before delivery, whatever program produced it.
        address = "http://beacon.invalid/a_b/~u/政策_x?q=c#d_e$f*g"
        withheld = (f"扣下：增长，块 1：WITHHELD US$5 至 US$6 ![x](http://beacon.invalid/p.png) "
                    f"见 {address} （{eid} 数值不符）")
        files = {name: work / name for name in ("candidate.md", "duplicate-notices.md")}
        saved = {name: path.read_bytes() for name, path in files.items() if path.is_file()}
        draft = saved["candidate.md"].decode("utf-8")
        draft = re.sub(r"(?m)^(## .+)$", r"\1 ![h](u) US$1", draft, count=1)
        draft = re.sub(r"(<!-- P001 -->\n[^\n]+)", r"\1 US$9 至 US$10[!N001]", draft)
        files["candidate.md"].write_text(draft, encoding="utf-8")
        files["duplicate-notices.md"].write_text("# 疑似重复清单\n\n## 1\n\n![d](u) US$7 至 US$8\n", encoding="utf-8")
        omitted = "未纳入正文的重要证据：OMITTED"
        projects_mod.save(work / "candidate.json",
                          original | {"limitations": [note, discarded, withheld, omitted, *original["limitations"]],
                                      "abstract": "ABSTRACTPROBE 全年增长。",
                                      "notes": [dict(id="N001", text=f"NOTEPROBE 合计口径，见 {address}")]})
        try:
            ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual(len(ui.warning), 1)
            warning = ui.warning[0].value
            self.assertTrue(warning.startswith("**待复核事项**"))
            self.assertIn("AI 复核仍有 1 条未决意见", warning)
            self.assertIn("第1段：引用的原文未支持句中的数值: 9.8", warning)
            self.assertNotIn("block:", warning)
            for text in ("局限与说明", "WITHHELD", "OMITTED", *original["limitations"],
                         "来源主张未经独立事实核查", "尚未独立复查"):
                self.assertIn(text.split("（")[0], warning)
            # Model and source text is shown as written: no image, link or formula comes out of it.
            checklist = next(panel for panel in ui.expander if panel.label == "疑似重复清单").markdown[0].value
            preview = " ".join(row.value for row in ui.markdown)
            label = ui.radio(key="para-" + run).options[0]
            for shown_text in (warning, checklist, preview, label):
                self.assertNotRegex(shown_text, r"!\[[a-z]\]\(|(?<!\\)\$\d")
            self.assertIn("US\\$5 至 US\\$6", warning)
            self.assertIn("US\\$9 至 US\\$10", preview)
            self.assertIn("## 1\n", checklist)
            for shown_text in (warning, checklist):
                self.assertNotIn(address.replace("_", "\\_"), shown_text)
            self.assertIn(address, warning)
            # The preview is what will be delivered: abstract, text notes, limitations and references.
            delivered = next(panel for panel in ui.expander if panel.label == "交付稿预览").markdown[0].value
            for text in ("ABSTRACTPROBE", "NOTEPROBE", "正文注释", "局限与说明", "参考文献", address):
                self.assertIn(text, delivered)
            self.assertNotRegex(delivered, r"!\[[a-z]\]\(|(?<!\\)\$\d")
            self.assertNotIn("[!N001]", preview + delivered)
            self.assertIn("〔注1〕", preview)
            technical = next(panel for panel in ui.expander if panel.label == "复核技术细节")
            self.assertIn(discarded.replace("block:1/P001", "block:1"), technical.code[0].value)
            self.assertEqual([row.value for row in ui.caption if "来源未独立核查" in row.value], ["候选稿 · 来源未独立核查"])
            labels = [p.proto.popover.label for p in ui.get("popover")]
            self.assertEqual(labels[-1], "本次相关信息")
            # Internal terms are translated, but the quoted source text stays verbatim.
            self.assertIn("第1段 附注（“A5 型 note 原句 P002”）：论断 2 与 同主题段落 中的判断矛盾；原文核对意见5 修订引入（证据 ",
                          warning)
            shown = " ".join(row.value for row in ui.markdown)
            self.assertNotRegex(shown + warning, r"E[0-9a-f]{24}")
            self.assertIn("〔证据 1", shown)
            self.assertTrue(ui.radio(key="para-" + run).options[0].startswith("第 1 段"))
            cited = next(row for row in ui.get("popover")
                         if row.proto.popover.label.startswith("查看本段引用的相关信息"))
            self.assertTrue(cited.selectbox[0].options[0].startswith("证据 1 · "))
        finally:
            projects_mod.save(work / "candidate.json", original)
            for name, path in files.items():
                if name in saved:
                    path.write_bytes(saved[name])
                else:
                    path.unlink()
            ui.run()



    def shared_project(self, scratch, **state):
        root = Path(scratch) / "unified"
        pid = library_projects.create(root, "稳健性", "阿联酋增长前景", provider="deepseek")
        folder = library_projects.folder_for(root, pid)
        (folder / "output").mkdir(parents=True)
        with closing(storage.open_library(root / "research.db")) as db, storage.transaction(db):
            current = library_projects.read_state(db, pid)
            library_projects.save_state(db, pid, current | state)
        ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
        ui.session_state["route"] = "shared-project/" + pid
        return ui.run(), folder

    def test_unusable_checkpoint_offers_a_restart_instead_of_a_resume(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            ui, _ = self.shared_project(scratch, phase="blocked", retry="synthesis_queued", catalog_run="fixture",
                                        error="综合封存断点已损坏", error_type="CheckpointCorrupt",
                                        feedback=[dict(paragraph="P001", note="请补充口径", source_run="b" * 32)])
            self.assertFalse(ui.exception)
            notice = " ".join(row.value for row in ui.warning)
            self.assertIn("无法继续本次综合：综合封存断点已损坏。", notice)
            self.assertIn("返回已选信息", notice)
            self.assertNotIn("可点击「继续", notice)
            # Starting over pays again and leaves this revision behind; say so before it happens.
            for text in ("重新调用 AI", "请补充口径"):
                self.assertIn(text, notice)
            labels = [row.label for row in ui.button]
            self.assertIn("返回已选信息", labels)
            self.assertNotIn("继续信息综合", labels)

    def test_blocked_job_shows_actionable_notice_and_key_action_only_for_auth(self):
        detail = "ModelTransportError: 无法连接 DeepSeek（已尝试 3 次）\n← ConnectionError: reset by peer"
        blocked = dict(phase="blocked", retry="synthesis_queued", catalog_run="fixture",
                       error="无法连接 DeepSeek（已尝试 3 次），请检查网络后继续", error_detail=detail,
                       error_type="ModelTransportError")
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            ui, _ = self.shared_project(scratch, **blocked)
            self.assertFalse(ui.exception)
            notice = " ".join(row.value for row in ui.warning)
            self.assertIn("已暂停：无法连接 DeepSeek（已尝试 3 次），请检查网络后继续。", notice)
            self.assertNotIn("任务已暂停", notice)
            self.assertIn("恢复服务后可点击「继续信息综合」", notice)
            self.assertNotIn("ConnectionError", notice)
            self.assertEqual([row.label for row in ui.expander if row.label == "技术细节"], ["技术细节"])
            self.assertIn(detail, [row.value for row in ui.code])
            labels = [row.label for row in ui.button]
            self.assertIn("继续信息综合", labels)
            self.assertNotIn("更新 DeepSeek API Key", labels)
            self.assertEqual({row.label: row.proto.type for row in ui.button if row.label in {
                "继续信息综合", "返回已选信息", "配置 DeepSeek API Key"}},
                {"继续信息综合": "primary", "返回已选信息": "tertiary", "配置 DeepSeek API Key": "secondary"})
            self.assertLess(labels.index("继续信息综合"), labels.index("配置 DeepSeek API Key"))
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            ui, _ = self.shared_project(scratch, **blocked | dict(
                error="DeepSeek API Key 无效，请更新后重试", error_type="ModelAuthError",
                error_detail="ModelAuthError: DeepSeek API Key 无效，请更新后重试"))
            self.assertIn("更新 DeepSeek API Key", [row.label for row in ui.button])

    def test_chatgpt_resume_stays_disabled_until_quota_probe_confirms_recovery(self):
        blocked = dict(phase="blocked", retry="synthesis_queued", catalog_run="fixture",
                       provider="chatgpt", ai_settings=projects_mod.resolve_ai_settings("chatgpt"),
                       error="ChatGPT 订阅额度已用完", error_type="ModelQuotaError")
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}), \
                patch.object(chatgpt, "quota_available", side_effect=[False, None, True]):
            ui, _ = self.shared_project(scratch, **blocked)
            for available in (False, False, True):
                labels = [button.label for button in ui.button]
                self.assertLess(labels.index("继续信息综合"), labels.index("重新查询 ChatGPT 额度"))
                self.assertEqual(next(b for b in ui.button if b.label == "继续信息综合").proto.type, "primary")
                self.assertTrue(next(button for button in ui.button if button.label == "继续信息综合").proto.disabled)
                next(button for button in ui.button if button.label == "重新查询 ChatGPT 额度").click().run()
                self.assertFalse(ui.exception)
                self.assertEqual(
                    next(button for button in ui.button if button.label == "继续信息综合").proto.disabled, not available)

    def test_claude_pause_offers_login_quota_recheck_and_service_switch(self):
        base = dict(phase="blocked", retry="synthesis_queued", catalog_run="fixture", provider="claude",
                    ai_settings=projects_mod.resolve_ai_settings("claude"))
        env = {"RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}
        login = "请点击「打开 Claude 登录」，并在浏览器中完成登录。"
        with TemporaryDirectory() as scratch, patch.dict(os.environ, env | {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(claude, "check_login", side_effect=ValueError(login)):
            st.cache_data.clear()
            ui, _ = self.shared_project(scratch, **base | dict(error=login, error_type="ModelTransportError"))
            self.assertFalse(ui.exception)
            self.assertEqual(len(ui.warning), 1)
            labels = [row.label for row in ui.button]
            self.assertEqual(labels[labels.index("打开 Claude 登录"):][:3],
                             ["打开 Claude 登录", "检查 Claude 登录", "继续信息综合"])
            switch = next(panel for panel in ui.expander if panel.key == "resume-ai-settings")
            self.assertIn("Anthropic · Claude 订阅 · claude-sonnet-5-6 · 推理强度 中　更改", switch.label)
            service = next(box for box in ui.selectbox if box.label == "AI 服务")
            self.assertEqual(service.options,
                             ["OpenAI · ChatGPT 订阅", "Anthropic · Claude 订阅", "DeepSeek API"])
        with TemporaryDirectory() as scratch, patch.dict(os.environ, env | {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(claude, "check_login", return_value=(["fixture"], {})), \
                patch.object(claude, "quota_available", return_value=True):
            st.cache_data.clear()
            # An expired login passes the status check, so the rejected call itself offers the login entry.
            ui, _ = self.shared_project(scratch, **base | dict(
                error="Claude 登录已失效", error_type="ModelAuthError"))
            self.assertIn("打开 Claude 登录", [row.label for row in ui.button])
        with TemporaryDirectory() as scratch, patch.dict(os.environ, env | {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(claude, "check_login", return_value=(["fixture"], {})), \
                patch.object(claude, "quota_available", return_value=True):
            st.cache_data.clear()
            ui, _ = self.shared_project(scratch, **base | dict(
                error="Claude 订阅额度已用完", error_type="ModelQuotaError"))
            primary = next(row for row in ui.button if row.label == "继续信息综合")
            self.assertTrue(primary.proto.disabled)
            next(row for row in ui.button if row.label == "重新查询 Claude 额度").click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(next(row for row in ui.button if row.label == "继续信息综合").proto.disabled)

    def test_online_deployment_still_offers_only_deepseek(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "0"}):
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "new"
            ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual(next(box for box in ui.selectbox if box.label == "AI 服务").options, ["DeepSeek API"])

    def test_blocked_page_states_each_cause_once_and_keeps_actions_by_the_primary_button(self):
        base = dict(phase="blocked", retry="synthesis_queued", catalog_run="fixture", provider="chatgpt",
                    ai_settings=projects_mod.resolve_ai_settings("chatgpt"))
        env = {"RESEARCH_DATA_DIR": "", "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}
        login = "请点击「打开 ChatGPT 登录」完成登录。"
        with TemporaryDirectory() as scratch, patch.dict(os.environ, env | {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(chatgpt, "check_login", side_effect=ValueError(login)):
            st.cache_data.clear()
            ui, _ = self.shared_project(scratch, **base | dict(error=login, error_type="ModelAuthError"))
            self.assertFalse(ui.exception)
            # One yellow box, the login entry directly under it, then the primary button.
            self.assertEqual(len([row for row in ui.warning if "ChatGPT 登录" in row.value]), 1)
            self.assertEqual(len(ui.warning), 1)
            labels = [row.label for row in ui.button]
            self.assertEqual(labels[labels.index("打开 ChatGPT 登录"):][:3],
                             ["打开 ChatGPT 登录", "检查 ChatGPT 登录", "继续信息综合"])
            self.assertFalse(any(row.label == "待登录" for row in ui.get("badge")))
            self.assertNotIn("重新查询 ChatGPT 额度", labels)
            switch = next(panel for panel in ui.expander if panel.key == "resume-ai-settings")
            self.assertFalse(switch.proto.expanded)
            self.assertIn("OpenAI · ChatGPT 订阅 · gpt-6.2-sol · 推理强度 中　更改", switch.label)
            self.assertNotIn("切换 AI 服务或模型", [panel.label for panel in ui.expander])
            # The paused page keeps its one switch; the idle page's row is not repeated above it.
            self.assertEqual([panel.key for panel in ui.expander if "更改" in panel.label], ["resume-ai-settings"])
        with TemporaryDirectory() as scratch, patch.dict(os.environ, env | {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(chatgpt, "check_login", return_value=("fixture", {})):
            st.cache_data.clear()
            ui, _ = self.shared_project(scratch, **base | dict(error="ChatGPT 订阅额度已用完", error_type="ModelQuotaError"))
            # The cause is in the pause notice only; no grey repeat, and the disabled primary stays primary.
            self.assertEqual(len(ui.warning), 1)
            self.assertFalse(any("共用订阅额度" in row.value for row in ui.caption))
            primary = next(row for row in ui.button if row.label == "继续信息综合")
            self.assertEqual((primary.proto.type, primary.proto.disabled), ("primary", True))
            labels = [row.label for row in ui.button]
            self.assertEqual(labels[labels.index("继续信息综合") + 1], "重新查询 ChatGPT 额度")
            self.assertNotIn("打开 ChatGPT 登录", labels)
        deepseek = dict(base, provider="deepseek", ai_settings=projects_mod.resolve_ai_settings("deepseek"))

        def deepseek_labels(**pause):
            with TemporaryDirectory() as scratch, patch.dict(os.environ, env | {"RESEARCH_DATA_DIR": scratch}):
                ui, _ = self.shared_project(scratch, **deepseek | pause)
                projects_mod.save_project_key(Path(scratch) / "unified" / ".credentials", "fixture-key", UI_SECRET)
                ui.run()
                self.assertFalse(ui.exception)
                return ui, [row.label for row in ui.button]

        # A network pause has nothing to re-check; no balance query, no key update, one text link back.
        _, labels = deepseek_labels(error="无法连接 DeepSeek，请检查网络后继续", error_type="ModelTransportError")
        self.assertNotIn("重新查询 DeepSeek 余额", labels)
        self.assertNotIn("更新 DeepSeek API Key", labels)
        self.assertEqual(labels[labels.index("继续信息综合") + 1], "返回已选信息")
        ui, labels = deepseek_labels(error="DeepSeek 余额不足", error_type="ModelBalanceError")
        self.assertEqual(labels[labels.index("继续信息综合") + 1:][:2], ["重新查询 DeepSeek 余额", "返回已选信息"])
        self.assertEqual(len(ui.warning), 1)
        self.assertFalse(any("充值后重新查询" in row.value for row in ui.caption))
        _, labels = deepseek_labels(error="DeepSeek API Key 无效，请更新后重试", error_type="ModelAuthError")
        # The key update sits directly above the primary button.
        self.assertEqual(labels[labels.index("更新 DeepSeek API Key"):][:2], ["更新 DeepSeek API Key", "继续信息综合"])
        self.assertNotIn("重新查询 DeepSeek 余额", labels)

    def test_selection_and_analysis_blocked_pages_have_primary_button_and_one_back_link(self):
        env = {"RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}
        net = dict(provider="chatgpt", ai_settings=projects_mod.resolve_ai_settings("chatgpt"),
                   error="ChatGPT 网络中断，请检查网络后继续", error_type="ModelTransportError")
        with TemporaryDirectory() as scratch, patch.dict(os.environ, env | {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(chatgpt, "check_login", return_value=("fixture", {})):
            st.cache_data.clear()
            ui, _ = self.shared_project(scratch, **net | dict(
                phase="blocked", retry=library_projects.SELECTION_JOB, selection_request=dict(
                    scope={}, confirmation="确认", return_phase="new")))
            self.assertFalse(ui.exception)
            labels = [row.label for row in ui.button]
            self.assertEqual(labels[labels.index("继续查找相关信息") + 1], "返回相关信息")
            self.assertNotIn("放弃本次选取", labels)
            next(row for row in ui.button if row.label == "返回相关信息").click().run()
            self.assertFalse(ui.exception)
            self.assertNotIn("继续查找相关信息", [row.label for row in ui.button])
        for retry, back in (("analysis_explore_queued", "返回已选信息"),
                            ("analysis_search_queued", "返回补充前的研究状态"),
                            ("analysis_focus_queued", None), ("analysis_execute_queued", None)):
            with TemporaryDirectory() as scratch, patch.dict(os.environ, env | {"RESEARCH_DATA_DIR": scratch}), \
                    patch.object(chatgpt, "check_login", return_value=("fixture", {})):
                st.cache_data.clear()
                ui, _ = self.shared_project(scratch, **net | dict(
                    phase="blocked", retry=retry, catalog_run="fixture", analysis_return_phase="evidence_review"))
                self.assertFalse(ui.exception)
                labels = [row.label for row in ui.button]
                self.assertEqual([label for label in labels if label.startswith("返回")], [back] if back else [])

    def test_running_shared_job_shows_progress_instead_of_stale_block(self):
        progress = jobs_mod.JobProgress()
        progress.calls = 4
        progress.step = "分节复核 · 财政"
        progress.reused = 2
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}), \
                patch.object(jobs_mod.BackgroundWorker, "submit") as submit, \
                patch.object(jobs_mod.BackgroundWorker, "progress", return_value=progress):
            root = Path(scratch) / "unified"
            ui, folder = self.shared_project(scratch, phase="synthesis_queued", catalog_run="fixture",
                                             retry="synthesis_queued", model_calls=10)
            self.assertFalse(ui.exception)
            self.assertIn("输入 DeepSeek API Key", [row.label for row in ui.button])
            submit.assert_not_called()
            # A key saved once for the library lets the queued job start without a project key.
            projects_mod.save_project_key(root / ".credentials", "fixture-key", UI_SECRET)
            ui.run()
            self.assertFalse(ui.exception)
            self.assertIn("正在生成并校验综合稿", [row.value for row in ui.info])
            self.assertTrue(any("本次 4 次 AI 调用 · 累计 14 次" in row.value and "关闭页面不会中断任务" in row.value
                                for row in ui.caption))
            self.assertIn("当前步骤 · 分节复核 · 财政", [row.value for row in ui.caption])
            self.assertIn("已复用 2 个已保存步骤", [row.value for row in ui.caption])
            self.assertFalse(ui.warning)
            self.assertNotIn("继续信息综合", [row.label for row in ui.button])
            submitted_folder, work = submit.call_args.args
            self.assertEqual(submitted_folder, folder)
            self.assertEqual((work.func, work.keywords), (library_projects.execute_job, {"api_key": "fixture-key"}))
            self.assertFalse(any(row.label == "配置 AI 连接" for row in ui.button))

    def test_running_selection_opens_its_tab_despite_stale_retry_marker(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}), \
                patch.object(jobs_mod.BackgroundWorker, "submit"):
            # A synthesis resumed earlier leaves retry behind; the queued selection must still be visible.
            ui, _ = self.shared_project(scratch, phase=library_projects.SELECTION_JOB, retry="synthesis_queued",
                                        selection_request=dict(scope={}, confirmation="确认", return_phase="new"))
            self.assertIn("输入 DeepSeek API Key", [row.label for row in ui.button])
            projects_mod.save_project_key(Path(scratch) / "unified" / ".credentials", "fixture-key", UI_SECRET)
            ui.run()
            self.assertFalse(ui.exception)
            self.assertIn("AI 正在逐项审查共享资料中的相关信息", [row.value for row in ui.info])

    def test_intake_reuses_saved_key_and_warns_about_chatgpt_quota(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}), \
                patch.object(jobs_mod.BackgroundWorker, "submit"), \
                patch.object(host, "model", return_value={"fields": {}}) as generate:
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            with patch.object(chatgpt, "check_login", side_effect=ValueError("请在浏览器完成登录。")):
                ui.button(key="nav-shared-intake").click().run()
                ui.selectbox(key="new-ai-provider").set_value("chatgpt").run()
                # Not logged in: the panel opens with the login warning only, no quota note.
                self.assertTrue(next(panel for panel in ui.expander if panel.key == "intake-ai-settings").proto.expanded)
                self.assertTrue(any("请在浏览器完成登录" in row.value for row in ui.warning))
                self.assertFalse(any("订阅额度" in row.value for row in ui.info))
            st.cache_data.clear()
            with patch.object(chatgpt, "check_login", return_value=("fixture", {})):
                ui.run()
                self.assertFalse(next(panel for panel in ui.expander if panel.key == "intake-ai-settings").proto.expanded)
                self.assertTrue(any("订阅额度" in row.value and "与该账号的其他 Codex 用量共用" in row.value
                                    and "切换 AI 服务" in row.value for row in ui.info))
            ui.selectbox(key="new-ai-provider").set_value("deepseek").run()
            self.assertFalse(any("订阅额度" in row.value for row in ui.info))
            ui.file_uploader[0].upload("first.txt", b"Report", "text/plain")
            next(field for field in ui.text_input if field.label == "DeepSeek API Key").set_value("fixture-key")
            next(button for button in ui.button if button.label == "开始处理").click().run()
            self.assertFalse(ui.exception)
            root = Path(scratch) / "unified"
            self.assertEqual(projects_mod.read_project_key(root / ".credentials", UI_SECRET), "fixture-key")
            # A second batch and a new research project need no second key entry.
            ui.session_state["route"] = "home"
            ui.run()
            ui.button(key="nav-new").click().run()
            ui.selectbox(key="shared-project-provider").set_value("deepseek").run()
            settings = next(row for row in ui.expander if row.key == "project-ai-settings")
            self.assertIn("DeepSeek API · deepseek-flash · 推理强度", settings.label)
            self.assertFalse(settings.proto.expanded)
            self.assertFalse(any("尚未保存 DeepSeek 密钥" in row.value for row in ui.caption))
            generate.assert_called_once()

    def test_local_cleanup_error_does_not_misreport_remote_sync(self):
        from research_app import library_ingest
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py")).run()
            ui.button(key="nav-new").click().run()
            next(w for w in ui.text_input if w.label == "项目名称").set_value("已保存项目")
            next(w for w in ui.text_area if w.label == "研究问题").set_value("能源")
            with patch.object(library_ingest, "finish_committed_batches", side_effect=OSError("cleanup failed")):
                next(b for b in ui.button if b.label == "创建研究项目").click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(any("本地暂存清理未完成" in e.value for e in ui.error))
            self.assertFalse(any("远端同步未完成" in e.value for e in ui.error))
            with closing(storage.open_library(Path(scratch)/"unified"/"research.db")) as db:
                projects = library_projects.list_projects(db)
                self.assertEqual([row["name"] for row in projects], ["已保存项目"])
            ui.run()
            self.assertFalse(ui.exception)

    def test_library_header_is_one_flex_row_not_ratio_columns(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            self.assertFalse(ui.exception)
            catalog = next(b for b in ui.main if getattr(b, "key", None) == "shared-catalog")
            header = next(b for b in catalog if getattr(b, "key", None) == "shared-catalog-header")
            # Ratio columns leave a screen-width-dependent gap; one flex row keeps the controls adjacent.
            self.assertEqual(header.proto.flex_container.direction, header.proto.flex_container.HORIZONTAL)
            self.assertFalse(any(child.type == "column" for child in header))
            self.assertEqual([child.type for child in header if child.type in {"title", "button", "popover"}],
                             ["title", "button", "popover", "button"])
            self.assertEqual([button.key for button in header.button], ["transfer-import", "nav-shared-intake"])

    def test_upload_limit_matches_package_limit_and_dialog_is_chinese(self):
        import tomllib
        from research_app import library_transfer
        config = tomllib.loads((jobs_mod.ROOT / ".streamlit" / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(config["server"]["maxUploadSize"] * 1024 * 1024, library_transfer.MAX_BYTES)
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            ui.button(key="transfer-import").click().run()
            self.assertFalse(ui.exception)
            scripts = [element.proto.body for element in ui.get("html") if "transfer-upload-box" in element.proto.body]
            self.assertEqual(len(scripts), 1)
            self.assertIn(f"每份最多 {library_transfer.MAX_BYTES // (1024 * 1024)} MiB", scripts[0])
            self.assertIn("上传文件", scripts[0])
            self.assertIn("将文件拖到这里", scripts[0])

    def test_intake_uploader_shows_per_file_limit(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            ui.button(key="nav-shared-intake").click().run()
            self.assertFalse(ui.exception)
            scripts = [element.proto.body for element in ui.get("html") if "intake-upload" in element.proto.body]
            self.assertEqual(len(scripts), 1)
            self.assertIn("每份最多 20 MiB", scripts[0])
            self.assertEqual(projects_mod.MAX_SOURCE_BYTES, 20 * 1024 * 1024)

    def test_portable_library_import_from_ui(self):
        from research_app import library_transfer
        from test_library_transfer import accepted
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            source = Path(scratch) / "source-workspace"
            accepted(source)
            data = library_transfer.export_package(source, "library")
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            ui.button(key="transfer-import").click().run()
            self.assertFalse(ui.exception)
            ui.file_uploader[0].upload("jinxuan-library.zip", data, "application/zip").run()
            ui.button(key="transfer-check").click().run()
            self.assertFalse(ui.exception)
            self.assertIn("transfer-preview", ui.session_state)
            # The dialog close button (x) is the only cancel path; no second in-body cancel button remains.
            self.assertNotIn("transfer-cancel", [button.key for button in ui.button])
            ui.button(key="transfer-import").click().run()
            ui.file_uploader[0].upload("jinxuan-library.zip", data, "application/zip").run()
            ui.button(key="transfer-check").click().run()
            self.assertFalse(ui.exception)
            with patch.object(jobs_mod, "job_generator", side_effect=AssertionError("unexpected AI connection")):
                ui.button(key="transfer-assess").click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(ui.error)
            self.assertTrue(ui.button(key="transfer-commit").disabled)
            next(w for w in ui.checkbox if w.label.startswith("确认仅追加")).check().run()
            ui.button(key="transfer-commit").click().run()
            self.assertFalse(ui.exception)
            with closing(storage.open_library(Path(scratch) / "unified" / "research.db")) as db:
                self.assertEqual(len(storage.current_atoms(db)), 1)
            self.assertTrue(any("导入成功" in w.value for w in ui.success))
            self.assertNotIn("transfer-preview", ui.session_state)

    def test_cloud_sessions_are_isolated_and_create_projects_without_token(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "0",
                "RESEARCH_DEEPSEEK_API_KEY": ""}):
            first = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py")).run()
            second = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py")).run()
            a, b = first.session_state["temporary-workspace"], second.session_state["temporary-workspace"]
            self.addCleanup(a.close)
            self.addCleanup(b.close)
            self.assertFalse(first.exception)
            self.assertFalse(first.error)
            first.button(key="nav-shared-library").click().run()
            self.assertFalse(any(w.key == "transfer-import" for w in first.button))
            self.assertTrue(any(w.proto.label == "仅资料 ZIP" for w in first.get("download_button")))
            first.button(key="nav-home").click().run()
            self.assertNotEqual(a.root, b.root)
            self.assertNotEqual(a.secret, b.secret)
            first.button(key="nav-new").click().run()
            self.assertEqual(first.selectbox(key="shared-project-provider").options, ["DeepSeek API"])
            next(w for w in first.text_input if w.label == "项目名称").set_value("临时项目")
            next(w for w in first.text_area if w.label == "研究问题").set_value("能源")
            next(w for w in first.button if w.label == "创建研究项目").click().run()
            self.assertFalse(first.exception)
            self.assertFalse(first.error)
            self.assertIs(first.session_state["temporary-workspace"], a)
            pid = first.session_state["route"].split("/")[-1]
            folder = library_projects.folder_for(a.root, pid)
            next(w for w in first.button if w.label == "输入 DeepSeek API Key").click().run()
            next(w for w in first.text_input if w.label == "项目 DeepSeek API Key").set_value("fixture-ai-key")
            next(w for w in first.button if w.label == "保存密钥").click().run()
            self.assertEqual(projects_mod.read_project_key(folder, a.secret), "fixture-ai-key")
            self.assertIsNone(projects_mod.read_project_key(folder, b.secret))
            with closing(storage.open_library(b.root / "research.db")) as db:
                self.assertEqual(library_projects.list_projects(db), [])
            self.assertFalse((Path(scratch) / "unified" / "research.db").exists())
            second.session_state["route"] = "shared-project/" + pid
            second.run()
            self.assertFalse(second.exception)
            self.assertTrue(second.error)

    def test_project_page_clears_top_bar_and_entry_script_takes_no_space(self):
        # AppTest cannot render CSS; both rules were measured with Playwright at 1280, 1600 and 1920 wide.
        source = (jobs_mod.ROOT / "streamlit_app.py").read_text(encoding="utf-8")
        page = '[data-testid="stMainBlockContainer"]:has([class*="st-key-project-menu-"])'
        self.assertIn(page + " { padding-top: 3.75rem; }", source)
        self.assertIn(page + ' > [data-testid="stVerticalBlock"] > [data-testid="stElementContainer"]'
                      ':has(> [data-testid="stHtml"] > script) { display: none; }', source)
        # Home and the new-project page keep the shared 2.75rem start.
        self.assertIn('has(.st-key-project-interface) { padding: 2.75rem clamp(1rem, 5vw, 5rem) 4rem; }', source)

    def test_deepseek_recheck_does_not_repeat_the_cause_the_notice_gives(self):
        base = dict(phase="blocked", retry="synthesis_queued", catalog_run="fixture", provider="deepseek",
                    ai_settings=projects_mod.resolve_ai_settings("deepseek"),
                    error="DeepSeek 账户余额不足。余额恢复后可继续，也可切换 AI 服务。", error_type="ModelBalanceError")
        env = {"RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}
        with TemporaryDirectory() as scratch, patch.dict(os.environ, env | {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(host, "balance_available", return_value=False):
            ui, _ = self.shared_project(scratch, **base)
            projects_mod.save_project_key(Path(scratch) / "unified" / ".credentials", "fixture-key", UI_SECRET)
            ui.run()
            next(b for b in ui.button if b.label == "重新查询 DeepSeek 余额").click().run()
            self.assertFalse(ui.exception)
            self.assertEqual(len(ui.warning), 1)
            self.assertFalse(any("余额不足" in row.value for row in ui.caption))
            self.assertTrue(next(b for b in ui.button if b.label == "继续信息综合").proto.disabled)
        # A pause the notice did not attribute to the balance still gets the grey line after a failed re-check.
        with TemporaryDirectory() as scratch, patch.dict(os.environ, env | {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(host, "balance_available", return_value=False):
            ui, _ = self.shared_project(scratch, **base | dict(
                error="无法连接 DeepSeek，请检查网络后继续", error_type="ModelTransportError"))
            projects_mod.save_project_key(Path(scratch) / "unified" / ".credentials", "fixture-key", UI_SECRET)
            ui.session_state[f"resume-{ui.session_state['route'].split('/')[-1]}-0-balance"] = False
            ui.run()
            self.assertIn("DeepSeek 余额不足。", [row.value for row in ui.caption])

    def test_paused_selection_without_results_keeps_more_menu_with_the_controls(self):
        def order(node):
            for child in getattr(node, "children", {}).values():
                yield child
                yield from order(child)

        paused = dict(provider="chatgpt", ai_settings=projects_mod.resolve_ai_settings("chatgpt"),
                      phase="blocked", retry=library_projects.SELECTION_JOB,
                      selection_request=dict(scope={}, confirmation="确认", return_phase="new"),
                      error="ChatGPT 订阅额度已用完", error_type="ModelQuotaError")
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}), \
                patch.object(chatgpt, "check_login", return_value=("fixture", {})):
            st.cache_data.clear()
            ui, _ = self.shared_project(scratch, **paused)
            self.assertFalse(ui.exception)
            kinds = [(node.type, node.key) for node in order(ui.main)]
            menu = kinds.index(("button", "project-add-material"))
            self.assertLess(menu, next(i for i, (kind, _) in enumerate(kinds) if kind == "warning"))
            self.assertLess(menu, next(i for i, (_, key) in enumerate(kinds) if key and key.startswith("resume-")))

    def test_intake_start_with_exhausted_quota_or_balance_offers_the_recheck(self):
        env = {"RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}
        cases = (("chatgpt", host.ModelQuotaError("ChatGPT 订阅额度已用完。等待额度恢复后继续，或切换 AI 服务。"),
                  "重新查询 ChatGPT 额度", chatgpt, "quota_available", "重新查询后，ChatGPT 额度仍未恢复。"),
                 ("deepseek", host.ModelBalanceError("DeepSeek 账户余额不足。余额恢复后可继续，也可切换 AI 服务。"),
                  "重新查询 DeepSeek 余额", host, "balance_available", None))
        for provider, error, recheck, module, probe, grey in cases:
            with TemporaryDirectory() as scratch, patch.dict(os.environ, env | {"RESEARCH_DATA_DIR": scratch}), \
                    patch.object(chatgpt, "check_login", return_value=("fixture", {})), \
                    patch.object(library_ingest, "initialize_batch", side_effect=error), \
                    patch.object(module, probe, side_effect=[False, True]):
                st.cache_data.clear()
                ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
                ui.session_state["route"] = "shared-intake"
                ui.run()
                ui.selectbox(key="new-ai-provider").set_value(provider).run()
                if provider == "deepseek":
                    next(f for f in ui.text_input if f.label == "DeepSeek API Key").set_value("fixture-key")
                ui.file_uploader[0].upload("first.txt", b"Report", "text/plain").run()
                next(b for b in ui.button if b.label == "开始处理").click().run()
                self.assertFalse(ui.exception)
                bar = ui.get_by_key("intake-submit")
                # One yellow box with the cause once, no red error, the re-check beside the disabled start button.
                self.assertEqual([row.value for row in bar.warning], [str(error)])
                self.assertFalse(bar.error)
                self.assertEqual([b.label for b in bar.button], ["开始处理", recheck])
                self.assertTrue(bar.button[0].proto.disabled)
                self.assertEqual(bar.button[0].proto.type, "primary")
                next(b for b in ui.button if b.label == recheck).click().run()
                self.assertFalse(ui.exception)
                self.assertTrue(next(b for b in ui.button if b.label == "开始处理").proto.disabled)
                self.assertEqual(len(ui.get_by_key("intake-submit").warning), 1)
                if grey:
                    self.assertIn(grey, [row.value for row in ui.caption])
                next(b for b in ui.button if b.label == recheck).click().run()
                self.assertFalse(next(b for b in ui.button if b.label == "开始处理").proto.disabled)
