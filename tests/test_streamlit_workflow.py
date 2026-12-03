import io
import os
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook

from research_app import workflow as app

CREDENTIAL_SECRET = None if sys.platform == "win32" else "synthetic-test-deployment-secret"


class StreamlitWorkflow(unittest.TestCase):
    def setUp(self):
        if CREDENTIAL_SECRET:
            import streamlit

            self.enterContext(patch.object(streamlit, "secrets", {"auth": {"cookie_secret": CREDENTIAL_SECRET}}))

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

    def test_legacy_local_import_waits_for_an_ai_key(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            with patch.object(app.host, "model", return_value={"fields": {}}) as model:
                folder = app.create("local-dev", "Legacy project", [("report.txt", b"Report text")], False)
                path = folder / "state.json"
                app.mutate(folder, 0, "bibliography_queued", phase="local_import_queued")
                queued = app.read(path)
                app.work_once(folder, None)
                self.assertEqual(app.read(path), queued)
                model.assert_not_called()
                app.work_once(folder, "test-key")
                state = app.read(path)
                self.assertEqual(state["phase"], "bibliography_review", state)
                self.assertEqual(state["books"]["sources/001.txt"]["parse_status"], "parsed")
                model.assert_called_once()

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

                app.append_sources(folder, state["revision"], [("supplement.txt", b"Supplementary report")])
                queued = app.read(state_path)
                self.assertEqual(queued["phase"], "bibliography_queued")
                new_source = queued["sources"][-1]["source"]
                self.assertFalse((folder / new_source).exists())
                app.work_once(folder, "test-key", expected_revision=state["revision"])
                self.assertEqual(app.read(state_path), queued)
                app.work_once(folder, None, expected_revision=queued["revision"])
                self.assertEqual(app.read(state_path), queued)
                app.work_once(folder, "test-key", expected_revision=queued["revision"])
                reset = app.read(state_path)
                self.assertEqual(reset["phase"], "bibliography_review", reset)
                self.assertEqual(reset["books"]["sources/001.txt"], state["books"]["sources/001.txt"])
                self.assertFalse(reset["books"][new_source]["confirmed"])
                self.assertEqual((folder / new_source).read_bytes(), b"Supplementary report")
                for field in ("scope", "task", "frozen_books", "retrieve_run", "synth_run", "pending_upload"):
                    self.assertNotIn(field, reset)
                self.assertEqual(reset["history"], state["history"])
                self.assertEqual(app.read(folder / "output/synth/synthesis.json"), publication)
                history = dict(reset, **reset["history"][0])
                self.assertEqual(len(app.evidence_view(folder, history)), 1)

                confirmed_books = {source: dict(book, confirmed=True) for source, book in reset["books"].items()}
                app.mutate(folder, reset["revision"], reset["phase"], phase="retrieve_queued",
                           retrieve_run="retrieve-updated", scope=scope, task=task,
                           books=confirmed_books, frozen_books=confirmed_books)
                app.work_once(folder, "test-key")
                updated = app.read(state_path)
                self.assertEqual(updated["phase"], "evidence_review", updated)
                self.assertEqual({job["source"] for job, _, _ in app.evidence_view(folder, updated)},
                                 {"sources/001.txt", new_source})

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

    def test_workbench_delete_requires_confirmation_and_removes_only_the_selected_project(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            waiting = app.create("local-dev", "待核对项目", [("first.txt", b"First document")], False)
            with patch.object(app.host, "model", return_value={"fields": {}}):
                app.work_once(waiting, "test-key")
            queued = app.create("local-dev", "其他项目", [("second.txt", b"Second document")], False)
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-home").click().run()
            self.assertEqual(ui.button(key=waiting.name).label, "继续处理")
            self.assertEqual(ui.button(key=queued.name).label, "查看项目")
            delete_key = "delete-" + waiting.name
            self.assertEqual(ui.button(key=delete_key).proto.type, "primary")

            ui.button(key=delete_key).click().run()
            self.assertTrue(waiting.is_dir())
            next(button for button in ui.button if button.label == "取消").click().run()
            self.assertTrue(waiting.is_dir())
            ui.button(key=delete_key).click().run()
            next(button for button in ui.button if button.label == "确认删除项目").click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(waiting.exists())
            self.assertEqual(app.projects("local-dev"), [queued / "state.json"])

    def test_project_deletion_waits_for_writes_and_retries_interrupted_cleanup(self):
        from filelock import Timeout

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = app.create("alice", "Report project", [("report.txt", b"Report")], False,
                                api_key="project-key", credential_secret="test-secret")
            with self.assertRaises(ValueError):
                app.delete_project("bob", folder.name)
            with app.project_lock(folder), self.assertRaises(Timeout):
                app.delete_project("alice", folder.name)
            self.assertTrue(folder.is_dir())

            with patch.object(app.shutil, "rmtree", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    app.delete_project("alice", folder.name)
            removed = folder.parent / ".deleted-projects" / folder.name
            self.assertTrue(removed.is_dir())
            self.assertFalse(folder.exists())
            app.work_once(folder, "project-key", expected_revision=0)
            with self.assertRaises(ValueError):
                app.save_project_key(folder, "project-key", "test-secret")
            self.assertFalse(folder.exists())
            self.assertEqual(app.projects("alice"), [])
            self.assertFalse(removed.exists())

    def test_source_type_tabs_save_citation_fields_without_online_candidates(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = app.create("local-dev", "书目核对", [("report.txt", b"Example report")], False)
            state_path = folder / "state.json"
            state = app.read(state_path)
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            source = "sources/001.txt"
            state["books"][source]["note"] = app.host.lookup({})[1]
            app.save(state_path, state)

            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertIn("正文已解析", [caption.value for caption in ui.caption])
            self.assertIn("缺少标题或 DOI，暂未联网匹配，可手动填写。", [caption.value for caption in ui.caption])
            self.assertNotIn("联网候选", [select.label for select in ui.selectbox])
            self.assertFalse(ui.warning)

            source_types = ("图书", "期刊", "报告", "图书章节", "网页", "其他")
            self.assertEqual([tab.label for tab in ui.tabs if tab.label in source_types], list(source_types))
            book = next(tab for tab in ui.tabs if tab.label == "图书")
            self.assertIn("ISBN", [field.label for field in book.text_input])
            self.assertNotIn("卷", [field.label for field in book.text_input])

            journal = next(tab for tab in ui.tabs if tab.label == "期刊")
            for label, value in (("文章标题", "Example report"), ("刊名", "Example Journal"), ("卷", "12")):
                next(field for field in journal.text_input if field.label == label).set_value(value)
            more = next(panel for panel in journal.expander if panel.label == "更多字段")
            next(field for field in more.text_input if field.label == "DOI").set_value("10.1234/example")
            next(button for button in journal.button if button.label == "确认资料信息").click().run()
            self.assertFalse(ui.exception)
            saved = app.read(state_path)["books"][source]
            self.assertTrue(saved["confirmed"])
            self.assertEqual(saved["source_type"], "journal_article")
            self.assertEqual(saved["fields"]["doi"]["value"], "10.1234/example")
            reference, = app.reference_rows({"units": [{"evidence_ids": ["evidence"]}]},
                                           {"evidence": {"source": source, "id": "evidence"}}, {source: saved})
            self.assertEqual(reference["type"], "journal_article")
            self.assertEqual(reference["container"], "Example Journal")
            self.assertEqual(reference["volume"], "12")
            self.assertEqual(reference["url"], "https://doi.org/10.1234/example")

    def test_image_review_requires_transcription_or_explicit_confirmation(self):
        from zipfile import ZipFile

        from PIL import Image
        from streamlit.testing.v1 import AppTest

        raw_image = io.BytesIO()
        Image.new("RGB", (2, 2), "white").save(raw_image, format="PNG")
        raw_document = io.BytesIO()
        with ZipFile(raw_document, "w") as archive:
            archive.writestr("word/document.xml", """
                <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                    xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
                    xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
                    <w:body><w:p><w:r><w:t>Example report</w:t>
                        <w:drawing><a:blip r:embed="first"/></w:drawing>
                        <w:drawing><a:blip r:embed="second"/></w:drawing>
                    </w:r></w:p></w:body>
                </w:document>""")
            archive.writestr("word/_rels/document.xml.rels", """
                <Relationships>
                    <Relationship Id="first" Type="test/image" Target="media/first.png"/>
                    <Relationship Id="second" Type="test/image" Target="media/second.png"/>
                </Relationships>""")
            archive.writestr("word/media/first.png", raw_image.getvalue())
            archive.writestr("word/media/second.png", raw_image.getvalue())

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = app.create("local-dev", "图片核对", [("report.docx", raw_document.getvalue())], False)
            state_path = folder / "state.json"
            state = app.read(state_path)
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            app.save(state_path, state)

            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue({"原件位置", "查看原文", "技术详情"}.isdisjoint(panel.label for panel in ui.expander))
            self.assertNotIn("核对说明", [field.label for field in ui.text_input])

            ui.text_area[0].set_value("Industry | GDP growth\nRetail | 6%")
            next(button for button in ui.button if button.label == "保存图片核对结果").click().run()
            self.assertTrue(ui.warning)
            self.assertEqual(app.read(state_path)["adapters"], {})

            ui.checkbox[1].check()
            next(button for button in ui.button if button.label == "保存图片核对结果").click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(ui.warning)
            saved = app.read(state_path)["adapters"]["sources/001.docx"]["images"]
            self.assertEqual([entry["status"] for entry in saved], ["transcribed", "no_research_text"])
            self.assertEqual(saved[0]["text"], "Industry | GDP growth\nRetail | 6%")
            self.assertNotIn("text", saved[1])
            self.assertIn("图片已全部核对", [caption.value for caption in ui.caption])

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

    def test_new_project_requires_an_ai_key_before_initialization(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit"):
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-new").click().run()
            self.assertFalse(ui.checkbox)
            next(field for field in ui.text_input if field.label == "项目名称").set_value("AI project")
            ui.file_uploader[0].upload("example.txt", b"Test report", "text/plain")
            next(button for button in ui.button if button.label == "初始化项目").click().run()
            self.assertEqual(ui.warning[0].value, "请填写项目的 DeepSeek API Key。")
            self.assertFalse(app.projects("local-dev"))

            next(field for field in ui.text_input if field.label == "项目 DeepSeek API Key").set_value("test-key")
            next(button for button in ui.button if button.label == "初始化项目").click().run()
            self.assertFalse(ui.exception)
            state_path, = app.projects("local-dev")
            self.assertEqual(state_path.parent.name, ui.session_state["route"])
            state = app.read(state_path)
            self.assertEqual(state["phase"], "bibliography_queued")
            self.assertTrue(state["online"])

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
            self.assertEqual(app.read_project_key(deepseek.parent, CREDENTIAL_SECRET), "project-key")
            self.assertIsNone(app.read_project_key(project_states["chatgpt"].parent, CREDENTIAL_SECRET))
            self.assertNotIn(b"project-key", (deepseek.parent / ".deepseek-key").read_bytes())
            self.assertNotIn("project-key", deepseek.read_text(encoding="utf-8"))

    def test_hosted_encrypted_keys_are_bound_to_a_project(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            secret = "synthetic-test-deployment-secret"
            first = app.create("alice", "First", [("first.txt", b"First report")], False,
                               api_key="first-key", credential_secret=secret)
            second = app.create("bob", "Second", [("second.txt", b"Second report")], False)
            protected = (first / ".deepseek-key").read_bytes()
            (second / ".deepseek-key").write_bytes(protected)
            self.assertEqual(app.read_project_key(first, secret), "first-key")
            self.assertIsNone(app.read_project_key(first, "changed-deployment-secret"))
            self.assertIsNone(app.read_project_key(second, secret))

    def test_existing_session_key_is_migrated_without_reconnecting(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit") as submit:
            folder = app.create("local-dev", "Existing project", [("report.txt", b"Report")], False)
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.session_state["project_keys"] = {folder.name: "existing-session-key"}
            ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual(app.read_project_key(folder, CREDENTIAL_SECRET), "existing-session-key")
            self.assertEqual(ui.session_state["project_keys"], {})
            submit.assert_any_call(folder, "existing-session-key", 0)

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
            next(field for field in ui.text_input if field.label == "项目 DeepSeek API Key").set_value("test-key")
            next(button for button in ui.button if button.label == "初始化项目").click().run()
            self.assertFalse(ui.exception)
            state_path, = app.projects("local-dev")
            state = app.read(state_path)
            self.assertEqual([item["label"] for item in state["sources"]], ["first.txt", "second.txt"])

    def test_supplementary_material_reuses_the_initial_key_in_a_new_session(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit") as submit:
            folder = app.create("local-dev", "Example project", [("original.txt", b"Existing report")], True,
                                api_key="original-project-key", credential_secret=CREDENTIAL_SECRET)
            with patch.object(app.host, "model", return_value={"fields": {}}):
                app.work_once(folder, "original-project-key")
            path = folder / "state.json"
            original = app.read(path)
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.run()
            self.assertIn("信息核对", [heading.value for heading in ui.subheader])
            next(button for button in ui.button if button.label == "返回项目设置").click().run()
            self.assertEqual(ui.title[0].value, "项目设置")
            self.assertNotIn("项目 DeepSeek API Key", [field.label for field in ui.text_input])
            next(button for button in ui.button if button.label == "保存补充资料").click().run()
            self.assertEqual(ui.error[0].value, "请上传需要补充的资料")
            self.assertEqual(app.read(path), original)
            next(button for button in ui.button if button.label == "取消").click().run()
            self.assertEqual(app.read(path), original)

            next(button for button in ui.button if button.label == "返回项目设置").click().run()
            ui.file_uploader[0].upload("additional.txt", b"Additional report", "text/plain")
            next(button for button in ui.button if button.label == "保存补充资料").click().run()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.session_state["route"], folder.name)
            queued = app.read(path)
            self.assertEqual(queued["phase"], "bibliography_queued")
            self.assertTrue(queued["pending_upload"])
            self.assertNotIn("输入 DeepSeek API Key 以继续任务", [button.label for button in ui.button])
            submit.assert_any_call(folder, "original-project-key", queued["revision"])

            def extract_title(_instructions, payload, *, api_key):
                self.assertEqual(api_key, "original-project-key")
                block, = payload["blocks"]
                self.assertEqual(block["text"], "Additional report")
                return {"fields": {"title": {"value": block["text"], "quote": block["text"],
                                             "chunk_id": block["chunk_id"]}}}

            with patch.object(app.host, "model", side_effect=extract_title) as model, patch.object(
                app.host, "lookup", return_value=([], "")
            ):
                app.work_once(folder, None)
                model.assert_not_called()
                self.assertEqual(app.read(path), queued)
                app.work_once(folder, app.read_project_key(folder, CREDENTIAL_SECRET))
                model.assert_called_once()
            ui.run()
            self.assertFalse(ui.exception)
            self.assertIn("信息核对", [heading.value for heading in ui.subheader])
            self.assertEqual(app.projects("local-dev"), [path])
            updated = app.read(path)
            self.assertTrue(updated["online"])
            self.assertEqual([row["label"] for row in updated["sources"]], ["original.txt", "additional.txt"])
            additional = updated["books"][updated["sources"][-1]["source"]]
            self.assertEqual(additional["fields"]["title"]["value"], "Additional report")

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
