import io
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook

from research_app import workflow as app


class StreamlitWorkflow(unittest.TestCase):
    def test_initialization_confirms_clear_books_and_flags_conflicts(self):
        def extract(_instructions, payload, *, api_key):
            first, second = payload["blocks"]
            return {"fields": {
                "title": {"value": first["text"], "chunk_id": first["chunk_id"], "quote": first["text"]},
                "author": {"value": second["text"], "chunk_id": second["chunk_id"], "quote": second["text"]},
            }}

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = app.create("alice", "Initialization", [
                ("clear.txt", b"Clear report\nAuthor One"),
                ("conflict.txt", b"Another report\nAuthor Two"),
            ], True)
            with patch.object(app.host, "model", side_effect=extract), patch.object(
                app.host, "lookup", side_effect=[([], ""), ([{"matched": True, "conflicts": ["author"]}], "")]
            ):
                app.work_once(folder, "test-key")
            state = app.read(folder / "state.json")
            self.assertEqual(state["phase"], "bibliography_review", state)
            self.assertTrue(state["books"]["sources/001.txt"]["auto_confirmed"])
            self.assertFalse(state["books"]["sources/002.txt"]["confirmed"])

    def test_codex_provider_is_available_only_locally(self):
        def flat_metadata(_instructions, payload):
            chunk = payload["blocks"][0]
            return {"title": {"value": "Report", "chunk_id": chunk["chunk_id"],
                              "quote": "Report"}}

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            with patch.object(app.chatgpt, "generate", side_effect=flat_metadata) as generate:
                with patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "0"}):
                    cloud = app.create("cloud", "Cloud", [("source.txt", b"Report")], False,
                                       provider="chatgpt")
                    app.work_once(cloud, None)
                    self.assertEqual(app.read(cloud / "state.json")["phase"], "blocked")
                    generate.assert_not_called()
                with patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "1"}):
                    local = app.create("local-dev", "Local", [("source.txt", b"Report")], False,
                                       provider="chatgpt")
                    app.work_once(local, None)
                    state = app.read(local / "state.json")
                    self.assertEqual(state["phase"], "bibliography_review")
                    self.assertEqual(state["books"]["sources/001.txt"]["fields"]["title"]["value"],
                                     "Report")
                    generate.assert_called_once()

    def test_local_import_works_without_a_key_or_network_calls(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            with patch.object(app.host, "model") as model, patch.object(app.host, "lookup") as lookup:
                folder = app.create("local-dev", "Offline",
                                    [("report.txt", b"Recorded locally")], True, local_only=True)
                self.assertEqual(app.read(folder / "state.json")["phase"], "local_import_queued")
                app.work_once(folder, None)
                state = app.read(folder / "state.json")
                self.assertEqual(state["phase"], "bibliography_review", state)
                self.assertEqual(state["books"]["sources/001.txt"]["parse_status"], "parsed")
                self.assertEqual(app.parsed_upload(folder, "sources/001.txt")["chunks"][0]["text"],
                                 "Recorded locally")
                model.assert_not_called()
                lookup.assert_not_called()

    def test_deepseek_transport_uses_supplied_key_and_retries_empty_json(self):
        blank = Mock(status_code=200)
        blank.json.return_value = {"choices": [{"finish_reason": "stop",
                                               "message": {"content": " "}}]}
        success = Mock(status_code=200)
        success.json.return_value = {"choices": [{"finish_reason": "stop",
                                                  "message": {"content": '{"ok": true}'}}]}
        with patch.object(app.host.requests, "post", side_effect=[blank, success]) as post:
            with self.assertRaisesRegex(ValueError, "API Key"):
                app.host.model("test", {}, api_key=None)
            self.assertFalse(post.called)
            self.assertEqual(app.host.model("test", {"source": "text"}, api_key="test-key"),
                             {"ok": True})
        self.assertEqual(post.call_count, 2)
        args, kwargs = post.call_args
        self.assertEqual(args, ("https://api.deepseek.com/chat/completions",))
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer test-key"})
        self.assertEqual(kwargs["json"]["model"], "deepseek-flash")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertNotIn("test-key", str(kwargs["json"]))

    def test_local_formats_keep_locations_and_formula_issues(self):
        html = b"<article><h1>Report</h1><table><tr><td>1,200</td><td>3</td></tr></table></article>"
        document = app.ingest.parse_document(html, "sources/001.html")
        app.validate.validate_parse(document)
        self.assertEqual(document["parse_status"], "parsed")
        self.assertEqual(document["chunks"][1]["text"], '"1,200",3')
        self.assertNotIn("web", document)
        workbook = Workbook()
        workbook.active.title = "Production"
        workbook.active.append(["Output", 1200])
        workbook.create_sheet("Forecast").append(["Forecast", "=1+2"])
        raw = io.BytesIO()
        workbook.save(raw)
        document = app.ingest.parse_document(raw.getvalue(), "sources/002.xlsx")
        app.validate.validate_parse(document)
        self.assertEqual(document["parse_status"], "partial")
        self.assertEqual(document["chunks"][0]["location"], "Production!A1:B1")
        self.assertIn("Forecast!B1", document["issues"][0])

    def test_two_review_gates_and_publication(self):
        def fake_model(system, data, *, api_key):
            self.assertEqual(api_key, "test-key")
            if "bibliographic" in system:
                block = data["blocks"][0]
                return {"fields": {"title": {"value": "Annual report", "quote": "Annual report",
                                             "chunk_id": block["chunk_id"]}}}
            if "extraction pass" in system:
                rows = data["target"]
                return {"evidence": [dict(chunk_id=row["chunk_id"], quote="Sales recovered.",
                           quote_start=200, summary="Sales recovered", topics=["sales"],
                           geography="UAE", reference_period="unknown", indicator="sales",
                           value=None, unit=None, basis=None, qualifier=None,
                           original_institution=None, publication_date=None, report_label="Annual report",
                           relevance="direct", relevance_reason="Sales is in scope", relation_anchors=[],
                           information_type="事实数据", information_subtype="变化数据",
                           classification_reason="Reported change", attribute_tags=[])
                           for row in rows if "Sales recovered." in row["text"]],
                        "reasons": {row["chunk_id"]: "Reviewed scope" for row in rows}}
            if "Compare the two" in system:
                return {"reviews": {row["chunk_id"]: {
                    "final_ids": [e["id"] for e in data["first"] if e["chunk_id"] == row["chunk_id"]],
                    "numeric_dispositions": [],
                                                       "relevance_candidates": [], "unresolved": []}
                                     for row in data["chunks"]}}
            eid = next(iter(data["evidence"]))
            statement = f"Sales recovered[{eid}]."
            return {"markdown": f"# Sales outlook\n\n## Sales recovered\n\n<!-- P001 -->\n{statement}\n",
                    "candidate": {"abstract": statement,
                                  "units": [{"id": "S001", "statement": "Sales recovered",
                                             "evidence_ids": [eid], "relation": "Scope result"}],
                                  "dispositions": {eid: {"status": "included", "important": True}},
                                  "paragraphs": [{"id": "P001", "unit_ids": ["S001"]}],
                                  "review": {"method": "same_context", "origin": "test",
                                             "coverage_note": "Checked evidence coverage.",
                                             "fidelity_note": "Checked fidelity.", "unresolved": []},
                                  "limitations": [], "references": [], "notes": []}}

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            with patch.object(app.host, "model", side_effect=fake_model):
                folder = app.create("alice", "Test", [("annual.txt", b"Annual report\nSales recovered.")], False)
                self.assertFalse(app.projects("bob"))
                state_path = folder / "state.json"
                app.work_once(folder, "test-key")
                state = app.read(state_path)
                self.assertEqual(state["phase"], "bibliography_review", state)
                self.assertEqual(state["books"]["sources/001.txt"]["fields"]["title"]["value"],
                                 "Annual report")
                scope = {"subject": "Sales", "geography": "UAE", "period": "2026",
                         "dimensions": ["sales"], "include": ["sales data"], "exclude": ["ads"],
                         "relation_policy": "source_explicit", "context_policy": "necessary_only",
                         "dependency": "document_local"}
                task = {"objective": "summarize sales", "language": "en",
                        "scope_confirmation": "Confirmed test scope.", "methods": ["thematic"]}
                app.mutate(folder, state["revision"], state["phase"], phase="retrieve_queued",
                           retrieve_run="retrieve", scope=scope, task=task,
                           frozen_books=state["books"], feedback=[])
                app.work_once(folder, "test-key")
                state = app.read(state_path)
                self.assertEqual(state["phase"], "evidence_review", state)
                self.assertFalse((folder / "output/retrieve").exists())
                self.assertEqual(len(app.evidence_view(folder, state)[0][2]["evidence"]), 1)
                with self.assertRaises(ValueError):
                    app.mutate(folder, state["revision"] - 1, state["phase"], phase="synthesis_queued")
                app.mutate(folder, state["revision"], state["phase"], phase="synthesis_queued",
                           synth_run="synth")
                app.work_once(folder, "test-key")
                state = app.read(state_path)
                self.assertEqual(state["phase"], "draft_review", state)
                self.assertFalse((folder / "output/synth").is_dir())
                app.mutate(folder, state["revision"], state["phase"], phase="publish_queued")
                app.work_once(folder, None)
                state = app.read(state_path)
                self.assertEqual(state["phase"], "published", state)
                self.assertEqual(state["history"][0]["audit"]["source_truth"], "unverified")
                self.assertTrue((folder / "output/synth/synthesis.html").is_file())
                publication = app.read(folder / "output/synth/synthesis.json")
                self.assertEqual(publication["publication"]["references"][0]["title"], "Annual report")
                self.assertNotIn("test-key", state_path.read_text(encoding="utf-8"))

    def test_workbench_and_module_tabs_render(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = app.create("local-dev", "界面测试", [("test.txt", b"Title")], False)
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual([heading.value for heading in ui.title], ["欢迎使用金轩写作系统"])
            welcome = "".join(item.proto.body for item in ui.get("html"))
            sections = ("<h3>资料搜索</h3>", "<h3>信息综合</h3>", "<h3>主题研究</h3>", "<h3>文稿写作</h3>",
                        "中国驻阿联酋大使馆经商处 | 国家信息中心", '<img class="welcome-art"')
            self.assertEqual(sorted(sections, key=welcome.index), list(sections))
            self.assertNotIn("主要功能", welcome)
            self.assertNotIn("开发者信息：", welcome)
            self.assertEqual([button.key for button in ui.button], ["nav-home", "nav-new"])
            self.assertFalse(ui.sidebar.selectbox)
            self.assertFalse(ui.sidebar.text_input)
            ui.button(key="nav-home").click().run()
            self.assertEqual([heading.value for heading in ui.title], ["研究工作台"])
            ui.session_state["route"] = folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual([tab.label for tab in ui.tabs],
                             ["资料搜索", "信息综合", "主题研究", "文稿写作", "文稿校对"])
            self.assertFalse(any("项目 AI 设置" in expander.label for expander in ui.expander))

    def test_cloud_new_project_offers_only_deepseek(self):
        import streamlit
        from streamlit.testing.v1 import AppTest

        class SignedIn(dict):
            is_logged_in = True

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "0"}
        ), patch.object(streamlit, "user", SignedIn(sub="cloud-account")):
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            self.assertFalse(ui.exception)
            self.assertFalse(ui.sidebar.text_input)
            ui.button(key="nav-new").click().run()
            self.assertFalse(ui.selectbox)
            self.assertTrue(any(field.label == "项目 DeepSeek API Key" for field in ui.text_input))

    def test_cloud_welcome_offers_login_before_project_access(self):
        import streamlit
        from streamlit.testing.v1 import AppTest

        with patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "0"}), patch.object(
            streamlit, "user", Mock(is_logged_in=False)
        ), patch.object(streamlit, "login") as login:
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            self.assertFalse(ui.exception)
            self.assertEqual([heading.value for heading in ui.title], ["欢迎使用金轩写作系统"])
            self.assertFalse(any(button.label == "新建项目" for button in ui.button))
            next(button for button in ui.button if button.label == "登录").click().run()
            login.assert_called_once()

    def test_new_project_enables_bibliography_without_checkboxes(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit"):
            for key, phase in ((None, "local_import_queued"), ("test-key", "bibliography_queued")):
                ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
                ui.run()
                ui.button(key="nav-new").click().run()
                self.assertFalse(ui.checkbox)
                next(field for field in ui.text_input if field.label == "项目名称").set_value(phase)
                if key:
                    next(field for field in ui.text_input
                         if field.label == "项目 DeepSeek API Key").set_value(key)
                ui.file_uploader[0].upload("example.txt", b"Test report", "text/plain")
                next(button for button in ui.button if button.label == "初始化项目").click().run()
                self.assertFalse(ui.exception)
                state_path = next(path for path in app.projects("local-dev")
                                  if path.parent.name == ui.session_state["route"])
                state = app.read(state_path)
                self.assertEqual(state["phase"], phase)
                self.assertEqual(state["online"], bool(key))

    def test_each_project_keeps_its_provider_and_key(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit"), patch.object(
            app.chatgpt, "check_login"
        ), patch.object(app.chatgpt, "start_browser_login") as login:
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            for provider in ("chatgpt", "deepseek"):
                ui.button(key="nav-new").click().run()
                next(field for field in ui.text_input if field.label == "项目名称").set_value(provider)
                ui.file_uploader[0].upload("example.txt", b"Test report", "text/plain")
                ui.selectbox(key="new-ai-provider").select(provider).run()
                if provider == "chatgpt":
                    ui.button(key="chatgpt-login-new").click().run()
                    login.assert_called_once()
                else:
                    next(field for field in ui.text_input
                         if field.label == "项目 DeepSeek API Key").set_value("project-key")
                next(button for button in ui.button if button.label == "初始化项目").click().run()
                self.assertFalse(ui.exception)
            project_states = {app.read(path)["provider"]: path for path in app.projects("local-dev")}
            self.assertEqual(set(project_states), {"chatgpt", "deepseek"})
            deepseek = project_states["deepseek"]
            self.assertEqual(ui.session_state["project_keys"], {deepseek.parent.name: "project-key"})
            self.assertNotIn("project-key", deepseek.read_text(encoding="utf-8"))

    def test_new_project_accepts_directory_upload(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit"):
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-new").click().run()
            ui.radio(key="project-upload-mode").set_value("文件夹").run()
            uploader = ui.file_uploader[0]
            self.assertEqual(uploader.label, "上传资料")
            self.assertTrue(uploader.accept_directory)
            uploader.upload("reports/first.txt", b"First report", "text/plain")
            uploader.upload("reports/archive/second.txt", b"Second report", "text/plain")
            next(field for field in ui.text_input if field.label == "项目名称").set_value("Folder project")
            next(button for button in ui.button if button.label == "初始化项目").click().run()
            self.assertFalse(ui.exception)
            state_path, = app.projects("local-dev")
            state = app.read(state_path)
            self.assertEqual([item["label"] for item in state["sources"]], ["first.txt", "second.txt"])

    def test_new_project_reports_each_missing_field(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-new").click().run()

            def submit():
                next(button for button in ui.button if button.label == "初始化项目").click().run()
                return [error.value for error in ui.error]

            self.assertEqual(submit(), ["请填写项目名称", "请上传资料"])
            next(field for field in ui.text_input if field.label == "项目名称").set_value("Example")
            self.assertEqual(submit(), ["请上传资料"])
            next(field for field in ui.text_input if field.label == "项目名称").set_value(" ")
            ui.file_uploader[0].upload("example.txt", b"Test report", "text/plain")
            self.assertEqual(submit(), ["请填写项目名称"])
            self.assertFalse(app.projects("local-dev"))


if __name__ == "__main__":
    unittest.main()
