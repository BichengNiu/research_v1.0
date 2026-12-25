from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, get_ident
import unittest
from unittest.mock import MagicMock, Mock, patch

from openpyxl import Workbook
import streamlit as st


from research_app import calls as calls_mod
from research_app import jobs as jobs_mod
from research_app import chatgpt
from research_core import common
from research_app import host
from research_core import ingest
from research_core import selection
from research_app.stages import selection as selection_mod
from research_app.stages.synthesis import wire as wire_mod
from research_app.stages.synthesis import collaboration as collaboration_mod
from research_core import retrieve
from research_core import validate
from research_app.stages.extraction import batches as batches_mod, contracts as contracts_mod, passes as passes_mod, protocol as protocol_mod
from research_app import intake as intake_mod, projects as projects_mod, references as references_mod
from test_atom_workflow import extract_bundle, stage_fixture, staged_project
from word_fixture import word_fixture

CREDENTIAL_SECRET = None if sys.platform == "win32" else "synthetic-test-deployment-secret"


def fixture_collaboration(generate, prompt, data, **options):
    result = options.get("initial")
    if result is None:
        result = generate(prompt, data)
    if options.get("audit") is not None:
        options["audit"].update(receipt_hash=common.key(["synthetic fixture", result]),
                                result_hash=common.key(result))
    return result


def intake_fixture(name, uploads, online, *, provider="deepseek", api_key=None, credential_secret=None, ai_settings=None):
    from uuid import uuid4
    folder = projects_mod.data_root() / "unified" / ".intake" / uuid4().hex
    return stage_fixture(folder, name, uploads, online, provider=provider, api_key=api_key,
                         credential_secret=credential_secret, ai_settings=ai_settings)


def intake_paths():
    return sorted((projects_mod.data_root() / "unified" / ".intake").glob("*/state.json"))


class StreamlitWorkflow(unittest.TestCase):
    def setUp(self):
        # These fixtures test stage contracts; collaboration itself is exercised by dedicated integration tests.
        self.enterContext(patch.object(collaboration_mod, "run", side_effect=fixture_collaboration))
        if CREDENTIAL_SECRET:
            self.enterContext(patch.dict(os.environ, {"RESEARCH_LOCAL_KEY": CREDENTIAL_SECRET}))

    def test_worker_blocks_without_persisting_credentials(self):
        key = "synthetic-test-api-key"
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Failure", [("report.txt", b"Test report")], False)
            state = projects_mod.read_project(folder)
            phase = state["phase"]
            with patch.dict(jobs_mod.JOBS, {phase: Mock(side_effect=RuntimeError(key + " backend failure"))}):
                jobs_mod.work_once(folder, key)
            blocked = projects_mod.read_project(folder)
            self.assertEqual(blocked["phase"], "blocked")
            self.assertEqual(blocked["retry"], phase)
            # Researchers see an actionable message; the raw cause is kept for diagnosis.
            self.assertEqual(blocked["error"], jobs_mod.UNEXPECTED_ERROR)
            self.assertEqual(blocked["error_type"], "RuntimeError")
            self.assertIn("RuntimeError: [密钥已隐藏] backend failure", blocked["error_detail"])
            self.assertNotIn(key, blocked["error_detail"])

    def test_initialization_confirms_clear_books_and_flags_conflicts(self):
        def extract(_instructions, payload, *, api_key, **settings):
            first, second = payload["blocks"]
            return {"source_type": "report", "fields": {
                "title": {"value": first["text"], "chunk_id": first["chunk_id"], "quote": first["text"]},
                "author": {"value": second["text"], "chunk_id": second["chunk_id"], "quote": second["text"]},
            }}

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Initialization", [
                ("clear.txt", b"Clear report\nAuthor One"),
                ("conflict.txt", b"Another report\nAuthor Two"),
            ], True)
            with patch.object(host, "model", side_effect=extract), patch.object(
                host, "lookup", side_effect=[([], ""), ([{"matched": True, "conflicts": ["author"]}], "")]
            ):
                jobs_mod.work_once(folder, "test-key")
                state = projects_mod.read(folder / "state.json")
                self.assertEqual(state["phase"], "bibliography_review", state)
                self.assertTrue(state["books"]["sources/001.txt"]["auto_confirmed"])
                self.assertTrue(state["books"]["sources/002.txt"]["confirmed"])
                self.assertTrue(intake_mod.lookup_book(state["books"]["sources/001.txt"])["confirmed"])
                self.assertFalse(intake_mod.lookup_book(state["books"]["sources/002.txt"])["confirmed"])

    def test_codex_provider_is_available_only_locally(self):
        def metadata(_instructions, payload, **settings):
            chunk = payload["blocks"][0]
            return {"fields": {"title": {"value": "Report", "chunk_id": chunk["chunk_id"],
                              "quote": "Report"}}}

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            with patch.object(chatgpt, "generate", side_effect=metadata) as generate, patch.object(chatgpt, "check_login") as login:
                with patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "0"}):
                    cloud = staged_project("cloud", "Cloud", [("source.txt", b"Report")], False,
                                       provider="chatgpt")
                    jobs_mod.work_once(cloud, None)
                    self.assertEqual(projects_mod.read(cloud / "state.json")["phase"], "blocked")
                    generate.assert_not_called()
                with patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "1"}):
                    local = staged_project("local-dev", "Local", [("source.txt", b"Report")], False,
                                       provider="chatgpt")
                    jobs_mod.work_once(local, None)
                    state = projects_mod.read(local / "state.json")
                    self.assertEqual(state["phase"], "bibliography_review")
                    self.assertEqual(state["books"]["sources/001.txt"]["fields"]["title"]["value"],
                                     "Report")
                    generate.assert_called_once()
                    login.assert_called_once()

    def test_pinned_action_bars_stick_via_their_layout_wrapper_and_pages_start_higher(self):
        # AppTest cannot render CSS; the rules were verified at 1280x720 with Playwright (see PR #99).
        source = (jobs_mod.ROOT / "streamlit_app.py").read_text(encoding="utf-8")
        bars = ":is(.st-key-intake-review-actions, .st-key-intake-submit)"
        self.assertIn('[data-testid="stLayoutWrapper"]:has(> ' + bars + ') {', source)
        self.assertIn('[data-testid="stMainBlockContainer"]:has(' + bars + ') {', source)
        self.assertIn('padding-top: 2.5rem;', source)

    def test_pinned_action_bar_fades_above_its_edge(self):
        source = (jobs_mod.ROOT / "streamlit_app.py").read_text(encoding="utf-8")
        bars = ":is(.st-key-intake-review-actions, .st-key-intake-submit)"
        self.assertIn('[data-testid="stLayoutWrapper"]:has(> ' + bars + ')::before {', source)
        self.assertIn("linear-gradient(to bottom, rgba(255, 255, 255, 0), #fff)", source)

    def test_wide_screens_cap_project_pages_and_keep_ai_panel_login_reachable(self):
        # AppTest cannot render CSS; the rules were verified with Playwright at 1280/1600/1920 (issue #123).
        source = (jobs_mod.ROOT / "streamlit_app.py").read_text(encoding="utf-8")
        self.assertIn(".st-key-project-interface { width: 100%; max-width: 68rem; margin-inline: auto; }", source)
        self.assertIn(".st-key-project-create { width: 100%; max-width: 55rem; margin-inline: auto; }", source)
        self.assertIn('st.container(key="project-create", gap="small")', source)
        # Open AI panel: the pinned bar follows the form instead of covering the login buttons; collapsed stays pinned.
        opened = '[data-testid="stMainBlockContainer"]:has(.st-key-intake-ai-settings details[open]) '
        bar = '[data-testid="stLayoutWrapper"]:has(> .st-key-intake-submit)'
        self.assertIn(opened + bar + " {" + chr(10) + "    position: static;", source)
        self.assertIn(opened + bar + "::before {" + chr(10) + "    display: none;", source)

    def test_uploader_file_names_show_in_full_at_every_width(self):
        # Streamlit middle-truncates chip text in JS; the title attribute carries the full name (Playwright 420/1000/1280).
        source = (jobs_mod.ROOT / "streamlit_app.py").read_text(encoding="utf-8")
        script = source[source.index("def localize_uploader"):source.index("def intake_upload")]
        self.assertNotIn("@media", script)
        self.assertIn('[data-testid="stFileChipName"][title]::after', script)
        self.assertIn("content: attr(title);", script)
        self.assertIn("overflow-wrap: anywhere;", script)
        self.assertIn("white-space: normal;", script)

    def test_pinned_bar_leaves_scrolled_controls_clear_and_wide_tables_fit_or_scroll_visibly(self):
        # Playwright 1280x720: scrollIntoView left the save button's bottom at 720 under a bar starting at 658; now 624.
        source = (jobs_mod.ROOT / "streamlit_app.py").read_text(encoding="utf-8")
        bars = ":is(.st-key-intake-review-actions, .st-key-intake-submit)"
        self.assertIn('[data-testid="stMain"]:has(' + bars + ') {' + chr(10) + "    scroll-padding-bottom: 6rem;", source)
        self.assertIn('st.columns([2, 3], gap="medium") if wide', source)
        self.assertIn("pinned=n == 1, width=150 if n == 1 else 72)", source)
        self.assertIn("可在表内左右滚动查看", source)

    def test_web_capture_timeout_has_its_own_message_and_other_failures_keep_theirs(self):
        from filelock import Timeout
        from streamlit.testing.v1 import AppTest

        cases = [(TimeoutError("timed out"), "抓取网页超时"), (ValueError("网址未指向公开网络。"), "网址未指向公开网络。"),
                 (OSError("connection reset"), "初始化失败"), (Timeout("batch.lock"), "初始化失败")]
        for error, expected in cases:
            with self.subTest(error=repr(error)), TemporaryDirectory() as scratch, patch.dict(
                os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
            ), patch.object(chatgpt, "check_login"),                     patch("research_app.library_ingest.initialize_web_batch", side_effect=error):
                ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
                ui.run()
                ui.button(key="nav-shared-library").click().run()
                ui.button(key="nav-shared-intake").click().run()
                ui.session_state["intake-source"] = "公开网页"
                ui.run()
                ui.text_input(key="intake-url").set_value("https://example.com/a").run()
                ui.checkbox(key="intake-url-approved").check().run()
                next(button for button in ui.button if button.label == "开始处理").click().run()
                self.assertFalse(ui.exception)
                self.assertEqual(len(ui.error), 1)
                self.assertIn(expected, ui.error[0].value)

    def test_import_dialog_has_default_width_and_one_cancel_path(self):
        import re
        source = (jobs_mod.ROOT / "streamlit_app.py").read_text(encoding="utf-8")
        self.assertIn('@st.dialog("导入研究数据", on_dismiss=clear_transfer_preview)', source)
        self.assertNotIn("取消导入", source)
        # The close button (x) is the one exit and it clears the same preview the removed button cleared.
        self.assertRegex(source, re.compile(r"def clear_transfer_preview\(\):\s+st\.session_state\.pop\(\"transfer-preview\", None\)"))

    def test_windows_uses_bundled_codex_without_searching_path(self):
        with TemporaryDirectory() as scratch:
            executable = Path(scratch) / "codex.exe"
            with (
                patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "1"}),
                patch.object(sys, "platform", "win32"),
                patch.object(chatgpt, "BUNDLED_CODEX", executable),
                patch.object(chatgpt.shutil, "which") as search_path,
            ):
                with self.assertRaisesRegex(ValueError, "内置 Codex CLI"):
                    chatgpt.codex_process()
                executable.touch()
                self.assertEqual(chatgpt.codex_process()[0], str(executable))
                search_path.assert_not_called()


    def test_deepseek_malformed_and_truncated_outputs_share_error_contract(self):
        for reason, content, expected in (("stop", "{", host.InvalidModelOutput),
                                          ("length", "{", host.OutputTruncated)):
            response = Mock(status_code=200)
            response.json.return_value = {"choices": [{"finish_reason": reason, "message": {"content": content}}]}
            with patch.object(host._session(), "post", return_value=response), self.assertRaises(expected):
                host.model("test", {}, api_key="test-key")
        self.assertIs(chatgpt.InvalidModelOutput, host.InvalidModelOutput)

    def test_deepseek_split_objects_and_unescaped_quotes_parse_without_model_retry(self):
        # Shapes recorded from live DeepSeek runs that previously blocked selection and synthesis.
        for content, expected in (
                ('{"reasons":{"1":"a"}}\n{"evidence":[]}', {"reasons": {"1": "a"}, "evidence": []}),
                ('{"decisions":{"1":{"role":"direct","reason":"称"非石油"增长"}}}',
                 {"decisions": {"1": {"role": "direct", "reason": '称"非石油"增长'}}}),
                ('{"reasons":{"1":"a"}}}', {"reasons": {"1": "a"}}),
                ('{"decisions":{"1":{"role":"direct"}}', {"decisions": {"1": {"role": "direct"}}}),
                ('{"draft":{"a":1}},"issues":{}}', {"draft": {"a": 1}, "issues": {}}),
                ('{"blocks":[{"t":1}}],"limitations":[]}', {"blocks": [{"t": 1}], "limitations": []}),
                ('{"reasons":{"1":"a"},"evidence":[{"x":1}]}\n{"reasons":{},"evidence":[{"x":2}]}',
                 {"reasons": {"1": "a"}, "evidence": [{"x": 1}, {"x": 2}]})):
            response = Mock(status_code=200)
            response.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
            with patch.object(host._session(), "post", return_value=response) as post:
                self.assertEqual(host.model("test", {}, api_key="test-key"), expected)
                self.assertEqual(post.call_count, 1)
        for content in ('{"a":1}{"a":2}', '{"a":{"k":1}}{"a":{"k":2}}', '{"a":"x', '{"class":"":"t26"}'):
            response = Mock(status_code=200)
            response.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
            with patch.object(host._session(), "post", return_value=response), \
                    self.assertRaises(host.InvalidModelOutput):
                host.model("test", {}, api_key="test-key")

    def test_deepseek_transport_uses_supplied_key_and_retries_empty_json(self):
        blank = Mock(status_code=200)
        blank.json.return_value = {"choices": [{"finish_reason": "stop",
                                               "message": {"content": " "}}]}
        success = Mock(status_code=200)
        success.json.return_value = {"choices": [{"finish_reason": "stop",
                                                  "message": {"content": '{"ok": true}'}}]}
        with patch.object(host._session(), "post", side_effect=[blank, success, success]) as post:
            with self.assertRaisesRegex(ValueError, "API Key"):
                host.model("test", {}, api_key=None)
            self.assertFalse(post.called)
            self.assertEqual(host.model("test", {"source": "text"}, api_key="test-key"),
                             {"ok": True})
            self.assertEqual(post.call_count, 2)
            args, kwargs = post.call_args
            host.model("test", {}, api_key="test-key", model_name="deepseek-v4-pro",
                           reasoning_effort="max")
            selected_request = post.call_args.kwargs["json"]
        self.assertEqual(args, ("https://api.deepseek.com/chat/completions",))
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer test-key"})
        self.assertEqual(kwargs["json"]["model"], "deepseek-flash")
        self.assertEqual(kwargs["json"]["thinking"], {"type": "disabled"})
        self.assertEqual(kwargs["json"]["max_tokens"], 16384)
        self.assertEqual(selected_request["model"], "deepseek-v4-pro")
        self.assertEqual(selected_request["thinking"], {"type": "enabled"})
        self.assertEqual(selected_request["reasoning_effort"], "max")
        self.assertNotIn("max_tokens", selected_request)
        self.assertFalse(kwargs["allow_redirects"])
        self.assertNotIn("test-key", str(kwargs["json"]))

    def test_initialization_saves_ai_settings_and_passes_them_to_worker(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(jobs_mod.BackgroundWorker, "submit"), \
                patch.object(host, "model", return_value={"fields": {}}) as generate:
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            ui.button(key="nav-shared-intake").click().run()
            ui.selectbox(key="new-ai-provider").set_value("deepseek").run()
            settings = next(panel for panel in ui.expander if panel.key == "intake-ai-settings")
            self.assertTrue(settings.proto.expanded)
            self.assertFalse(any(button.label == "开始处理" for button in settings.button))
            ui.file_uploader[0].upload("first.txt", b"Report", "text/plain")
            model = ui.selectbox(key="new-ai-deepseek-model")
            effort = ui.selectbox(key="new-ai-deepseek-effort")
            self.assertEqual((model.value, effort.value), ("deepseek-flash", "none"))
            model.set_value("deepseek-v4-pro")
            effort.set_value("high")
            next(field for field in ui.text_input if field.label == "DeepSeek API Key").set_value("test-key")
            next(button for button in ui.button if button.label == "开始处理").click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(any(widget.label == "AI 模型" for widget in ui.selectbox))
            state_path, = intake_paths()
            folder = state_path.parent
            state = projects_mod.read_project(folder)
            self.assertEqual(state["ai_settings"], {"model_name": "deepseek-v4-pro", "reasoning_effort": "high"})
            generate.assert_called_once()
            self.assertEqual(generate.call_args.kwargs, {"api_key": "test-key", **state["ai_settings"]})

    def test_long_material_initialization_sends_one_metadata_batch(self):
        lines = ["Cover title", *(f"Body paragraph {index}" for index in range(60)), "Publisher: Example Press"]
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("alice", "Long file", [("report.txt", "\n".join(lines).encode())], False)
            state = projects_mod.read_project(folder)
            generate = Mock(return_value={"fields": {}})
            intake_mod.bibliography(folder, state, generate)
            generate.assert_called_once()
            submitted = [row["text"] for row in generate.call_args.args[1]["blocks"]]
            self.assertLessEqual(len(submitted), 20)
            self.assertIn(lines[0], submitted)
            self.assertIn(lines[-1], submitted)

    def test_parse_warning_appears_in_inline_extraction_form(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = intake_fixture("Parse problems", [("report.txt", b"Report")], False)
            state = projects_mod.read_project(folder)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            projects_mod.save(folder / "state.json", dict(state, phase="blocked", retry="retrieve_queued",
                     parse_issues=[{"source": "sources/001.txt", "reason": "无法读取正文"}]))
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "intake/"+folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(any(button.label == "开始提取" for button in ui.button))
            self.assertNotIn("研究主题", [field.label for field in ui.text_input])
            self.assertTrue(any("report.txt 解析未完成" in warning.value for warning in ui.warning))



    def test_local_formats_keep_locations_and_formula_issues(self):
        html = b"<article><h1>Report</h1><table><tr><td>1,200</td><td>3</td></tr></table></article>"
        document = ingest.parse_document(html, "sources/001.html")
        validate.validate_parse(document)
        self.assertEqual(document["parse_status"], "parsed")
        self.assertEqual(document["chunks"][1]["text"], '"1,200",3')
        self.assertNotIn("web", document)
        workbook = Workbook()
        workbook.active.title = "Production"
        workbook.active.append(["Output", 1200])
        workbook.create_sheet("Forecast").append(["Forecast", "=1+2"])
        raw = io.BytesIO()
        workbook.save(raw)
        document = ingest.parse_document(raw.getvalue(), "sources/002.xlsx")
        validate.validate_parse(document)
        self.assertEqual(document["parse_status"], "partial")
        self.assertEqual(document["chunks"][0]["location"], "Production!A1:B1")
        self.assertIn("Forecast!B1", document["issues"][0])

    def test_two_review_gates_and_publication(self):
        from test_synthesize import section_model

        def fake_model(system, data, *, api_key, **settings):
            self.assertEqual(api_key, "test-key")
            if system.startswith("Read the supplied excerpts for bibliographic metadata"):
                block = data["blocks"][0]
                return {"fields": {"title": {"value": "Annual report", "quote": "Annual report",
                                             "chunk_id": block["chunk_id"]}}}
            if "taxonomy" in data and "first" not in data:
                code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "变化数据")
                return {"evidence": [dict(source_id=excerpt, claim="Sales recovered",
                                           subjects=["sales"], why="Reported change",
                                           details=[dict(field="geography", value="UAE"),
                                                    dict(field="indicator", value="sales")],
                                           relation_anchors=[], **{"class": code})
                                    for block, row in data["target"].items()
                                    for excerpt, text in row["excerpts"].items() if "Sales recovered." in text],
                        "reasons": {block: "Reviewed" for block in data["target"]}}
            if "taxonomy" in data and "first" in data:
                return {"reviews": {block: dict(
                    reason="Checked", edits=[]) for block in data["target"]}}
            if "Select evidence" in system:
                if "first" in data:
                    return {"decisions": dict.fromkeys(data["first"])}
                return {"decisions": {row["id"]: {"role": "direct", "reason": "Fixture"}
                                      for row in data["atoms"]}}
            eid = next(iter(data["evidence"]))
            claim = {"text": "Sales recovered", "evidence_ids": [eid]}
            return {"title": "Sales outlook",
                    "blocks": [{"kind": "heading", "level": 2, "text": "Sales recovered"},
                               {"kind": "paragraph", "claims": [dict(claim)]}],
                    "abstract": [claim], "important_evidence": [eid],
                    "omissions": {}, "limitations": []}

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            with patch.object(host, "model", side_effect=section_model(
                    fake_model, title="Sales outlook", topic="Sales trends")):
                folder = staged_project("alice", "Test", [("annual.txt", b"Annual report\nSales recovered.")], False)
                self.assertFalse((projects_mod.data_root() / "test-workspaces" / "bob").exists())
                state_path = folder / "state.json"
                jobs_mod.work_once(folder, "test-key")
                state = projects_mod.read(state_path)
                self.assertEqual(state["phase"], "bibliography_review", state)
                self.assertEqual(state["books"]["sources/001.txt"]["fields"]["title"]["value"],
                                 "Annual report")
                task = {"objective": "summarize sales", "language": "en",
                        "scope_confirmation": "Confirmed test scope.", "methods": ["thematic"]}
                with self.assertRaisesRegex(ValueError, "请先确认"):
                    jobs_mod.mutate(folder, state["revision"], state["phase"], phase="retrieve_queued")
                state["books"]["sources/001.txt"]["confirmed"] = True
                jobs_mod.mutate(folder, state["revision"], state["phase"], phase="retrieve_queued",
                           retrieve_run="retrieve", books=state["books"],
                           frozen_books=state["books"], feedback=[])
                jobs_mod.work_once(folder, "test-key")
                state = projects_mod.read(state_path)
                self.assertEqual(state["phase"], "evidence_review", state)
                _, audit, evidence, _ = retrieve.read_publication(folder, "retrieve")
                self.assertEqual(audit["evidence_count"], 1)
                self.assertEqual([row["summary"] for row in evidence.values()], ["Sales recovered"])
                self.assertEqual([row["report_label"] for row in evidence.values()], ["annual.txt"])
                self.assertTrue(all("context_for" not in row for row in evidence.values()))
                self.assertNotIn("task", state)
                with self.assertRaises(ValueError):
                    jobs_mod.mutate(folder, state["revision"] - 1, state["phase"], phase="synthesis_queued")
                _,_,atoms,checksum = selection.catalog(folder,state["catalog_run"])
                request = dict(run="selection",objective=task["objective"])
                generate = jobs_mod.job_generator(state,"test-key",compact=False)
                policy = selection_mod.selection_policy(generate.execution_identity)
                decisions, receipts = selection_mod.review_selection(folder,request,generate,atoms,{},policy)
                selection.publish(folder,request["run"],state["catalog_run"],task["objective"],decisions,
                                      catalog_hash=checksum,review_receipts=receipts,policy=policy)
                jobs_mod.mutate(folder, state["revision"], state["phase"], phase="synthesis_queued",
                           synth_run="synth", task=task, retrieve_run=request["run"])
                jobs_mod.work_once(folder, "test-key")
                state = projects_mod.read(state_path)
                self.assertEqual(state["phase"], "draft_review", state)
                self.assertFalse((folder / "output/synth").is_dir())
                jobs_mod.mutate(folder, state["revision"], state["phase"], phase="publish_queued")
                jobs_mod.work_once(folder, None)
                state = projects_mod.read(state_path)
                self.assertEqual(state["phase"], "published", state)
                self.assertEqual(state["history"][0]["audit"]["source_truth"], "unverified")
                self.assertTrue((folder / "output/synth/synthesis.html").is_file())
                publication = projects_mod.read(folder / "output/synth/synthesis.json")
                self.assertEqual(publication["publication"]["references"][0]["title"], "Annual report")
                self.assertNotIn("test-key", state_path.read_text(encoding="utf-8"))


    def test_synthesis_transport_short_ids_roundtrip_without_changing_source_text(self):
        first, second = "E" + "1"*24, "E" + "2"*24
        payload = {"evidence": {first: {"id": first, "quote": first},
                                second: {"id": second, "quote": "原文数值", "summary": "数值", "source_hash": "hash",
                                         "location": "body/1", "value": "4", "unit": "%", "qualifier": "约"}},
                   "draft": {"important_evidence": [second],
                             "omissions": {first: "待核对"}},
                   "validation_feedback": "检查 " + second}
        original = deepcopy(payload)
        def model(prompt, data):
            self.assertIn("@E1", prompt)
            self.assertEqual(set(data["evidence"]), {"@E1", "@E2"})
            self.assertEqual(data["evidence"]["@E1"], {"id": "@E1", "quote": first})
            self.assertEqual(data["draft"]["important_evidence"], ["@E2"])
            self.assertNotIn("source_hash", data["evidence"]["@E2"])
            self.assertEqual(data["evidence"]["@E2"]["qualifier"], "约")
            self.assertEqual(data["evidence"]["@E2"]["location"], "body/1")
            self.assertEqual(data["validation_feedback"], "检查 @E2")
            return {"blocks": [{"kind": "paragraph", "claims": [
                    {"text": "原文数值", "evidence_ids": ["@E2"]}]}],
                    "omissions": {"@E1": "不在范围"}, "issue": "检查 @E2"}
        result = wire_mod.compact_synthesis_call("Test", payload, generate=model)
        self.assertEqual(payload, original)
        self.assertEqual(result["blocks"][0]["claims"][0]["evidence_ids"], [second])
        self.assertEqual(result["omissions"], {first: "不在范围"})
        self.assertEqual(result["issue"], "检查 " + second)
        for invalid in ("@E3", first):
            with self.assertRaises(host.InvalidModelOutput):
                wire_mod.compact_synthesis_call("Test", payload,
                    generate=lambda *_: {"evidence_ids": [invalid]})

    def test_numeric_qualifier_comes_from_anchored_original_text(self):
        text = "约7%和26%\n实际增长9%\nTurnover 20%\nTurnover over 30%"
        document = ingest.parse_document(text.encode(), "sources/001.txt")
        chunks = document["chunks"]
        model = Mock(return_value={"evidence": [
            dict(chunk_id=chunks[0]["chunk_id"], quote=chunks[0]["text"], quote_start=0,
                 summary="Approximate growth", value="26", value_literal="26%", unit="%", qualifier=None),
            dict(chunk_id=chunks[1]["chunk_id"], quote=chunks[1]["text"], quote_start=0,
                 summary="Actual growth", value="9", value_literal="9%", unit="%", qualifier="约"),
            dict(chunk_id=chunks[2]["chunk_id"], quote=chunks[2]["text"], quote_start=0,
                 summary="Exact turnover", value="20", value_literal="20%", unit="%", qualifier="over"),
            dict(chunk_id=chunks[3]["chunk_id"], quote=chunks[3]["text"], quote_start=0,
                 summary="Lower bound on turnover", value="30", value_literal="30%", unit="%"),
        ], "reasons": {row["chunk_id"]: "Reviewed" for row in chunks}})
        evidence, _ = passes_mod.candidate_pass(document, chunks, [], [], model,
                                         report_label="Sales")
        self.assertEqual([row["qualifier"] for row in evidence.values()], ["约", None, None, "over"])

    def test_retry_context_preserves_explicit_reference_without_unrelated_text(self):
        document = ingest.parse_document(
            ("图1：石油产量\n" + "\n".join(f"背景段落{i}" for i in range(30)) +
             "\n具体趋势参见图1。").encode(), "sources/001.txt")
        chunks = document["chunks"]
        target = chunks[-1]["chunk_id"]
        calls = []
        def model(prompt, payload):
            calls.append(payload)
            rows = payload["target"]
            return {"evidence": [], "reasons": {r["chunk_id"]: "Reviewed" for r in rows
                if len(calls) > 1 or r["chunk_id"] != target}}
        passes_mod.candidate_pass(document, chunks, [], [], model, report_label="Report")
        self.assertEqual(len(calls), 2)
        visible = {row["chunk_id"] for row in calls[1]["adjacent"]}
        self.assertIn(chunks[0]["chunk_id"], visible)
        self.assertIn(chunks[-2]["chunk_id"], visible)
        self.assertNotIn(chunks[15]["chunk_id"], visible)

    def test_candidate_pass_rechecks_only_chunks_missing_a_judgment(self):
        document = ingest.parse_document(b"Export strategy\nSource credits", "sources/001.txt")
        first, second = document["chunks"]
        model = Mock(side_effect=[
            {"evidence": [dict(chunk_id=first["chunk_id"], quote=first["text"], quote_start=0,
                               summary="Export strategy")], "reasons": {first["chunk_id"]: "Relevant"}},
            {"evidence": [], "reasons": {second["chunk_id"]: "Publication credits are outside the topic"}},
        ])
        on_missing = Mock()
        evidence, reasons = passes_mod.candidate_pass(document, document["chunks"], [], [], model,
                                               report_label="Report", on_missing=on_missing)
        self.assertEqual([row["quote"] for row in evidence.values()], [first["text"]])
        self.assertEqual(list(reasons), [first["chunk_id"], second["chunk_id"]])
        retry = model.call_args.args[1]
        self.assertEqual(retry["target"], [passes_mod.model_block(second)])
        self.assertEqual(retry["coverage_feedback"], {"missing_chunk_ids": [second["chunk_id"]]})
        on_missing.assert_called_once_with(missing=1, attempt=1)



    def test_parallel_retrieval_keeps_completed_batches_and_resumes_in_source_order(self):
        raw = b"\n".join([b"Publication credits"] * 65)
        document = ingest.parse_document(raw, "sources/001.txt")
        chunks = document["chunks"]
        job = {"parse_checksum": "test-parse"}
        first_id, second_id = chunks[0]["chunk_id"], chunks[20]["chunk_id"]
        second_started = Event()
        first_failed = Event()
        calls = []
        writes = []
        writer = get_ident()

        def respond(instructions, payload):
            if "target" in payload:
                return {"evidence": [], "reasons": {row["chunk_id"]: "Out of scope"
                                                    for row in payload["target"]}}
            return {"reviews": {row["chunk_id"]: {"reason": "Checked", "reject": {}, "add": [], "numbers": {}}
                                for row in payload["chunks"]}}

        def interrupted(instructions, payload):
            cid = (payload.get("target") or payload["chunks"])[0]["chunk_id"]
            calls.append(cid)
            if cid == first_id:
                self.assertTrue(second_started.wait(5), "The second batch must run while the first waits")
                if calls.count(first_id) == 2:
                    raise ValueError("Connection interrupted")
            elif cid == second_id:
                second_started.set()
                self.assertTrue(first_failed.wait(5), "The project worker must observe the failed batch")
            else:
                self.fail("Started another batch after the failure")
            return respond(instructions, payload)

        def progress(_stage, *, active_batches, failed_batches, **_details):
            if [batch["batch"] for batch in active_batches] == [2]:
                self.assertEqual(failed_batches, [1])
                first_failed.set()

        original_save = common.save_record

        def save(path, value, **options):
            if path.parent == records:
                writes.append(get_ident())
            original_save(path, value, **options)

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "2"}), \
                patch.object(contracts_mod, "ATOM_OUTPUT_TOKENS", 20 * batches_mod.atom_output_estimate({"text": "Publication credits"}, 0)), \
                patch.object(common, "save_record", side_effect=save):
            checkpoint = Path(scratch) / "checkpoints"
            records = batches_mod.atom_checkpoint(checkpoint, job, [], interrupted, "Report")
            with self.assertRaisesRegex(ValueError, "Connection interrupted"):
                extract_bundle(document, job, [], checkpoint, interrupted,
                                   report_label="Report", on_progress=progress)
            self.assertIn("first", common.load_record(records / "0.json"))
            second_record = common.load_record(records / "20.json")
            self.assertIn("first", second_record)
            self.assertEqual(second_record["accepted"], {})
            self.assertEqual(calls.count(second_id), 1)
            self.assertFalse((records / "40.json").exists())

            resumed_calls = []

            def resumed(instructions, payload):
                resumed_calls.append((payload.get("target") or payload["chunks"])[0]["chunk_id"])
                return respond(instructions, payload)

            bundle = extract_bundle(document, job, [], checkpoint, resumed,
                                        report_label="Report", on_progress=Mock())
            self.assertEqual(resumed_calls.count(first_id), 1)
            self.assertEqual(resumed_calls.count(second_id), 1)
            self.assertEqual(len(resumed_calls), 6)
            self.assertEqual([row["chunk_id"] for row in bundle["reviews"]],
                             [row["chunk_id"] for row in chunks])
            self.assertEqual(set(writes), {writer})

    def test_single_chunk_output_limit_is_not_retried_pointlessly(self):
        calls = []
        def evaluate(pending, done, errors, attempt):
            calls.append(attempt)
            raise host.OutputTruncated("provider output limit")
        with self.assertRaises(passes_mod.BatchReviewError):
            passes_mod.complete_blocks([{"chunk_id": "one"}], evaluate, lambda *_: None, "failed")
        self.assertEqual(calls, [0])

    def test_model_timeout_splits_once_and_keeps_other_batches_running(self):
        raw = b"\n".join([b"Publication credits"] * 45)
        document = ingest.parse_document(raw, "sources/001.txt")
        ids = [row["chunk_id"] for row in document["chunks"]]
        job = {"parse_checksum": "timeout-test"}
        for failing_stage in ("extract", "review"):
            with self.subTest(stage=failing_stage), TemporaryDirectory() as scratch, patch.dict(
                os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "1"}
            ), patch.object(contracts_mod, "ATOM_OUTPUT_TOKENS", 20 * batches_mod.atom_output_estimate({"text": "Publication credits"}, 0)):
                checkpoint = Path(scratch)
                progress, interrupted, resumed = [], [], []

                def respond(prompt, payload, *, timeout=None, fail=True):
                    stage = "extract" if "target" in payload else "review"
                    group = [row["chunk_id"] for row in payload.get("target", payload.get("chunks"))]
                    (interrupted if fail else resumed).append((stage, group, timeout))
                    if fail and stage == failing_stage and group[0] == ids[0]:
                        raise host.ModelTimeoutError("ChatGPT timed out")
                    if stage == "extract":
                        return dict(evidence=[], reasons=dict.fromkeys(group, "Out of scope"))
                    return dict(reviews={cid: dict(reason="Checked", reject={}, add=[], numbers={}) for cid in group})

                with self.assertRaisesRegex(passes_mod.BatchReviewError, "第 1 批.*ChatGPT timed out"):
                    extract_bundle(document, job, [], checkpoint, respond, report_label="Report",
                                   on_progress=lambda _stage, **detail: progress.append(detail))
                self.assertEqual([(group, timeout) for stage, group, timeout in interrupted if stage == failing_stage],
                                 [(ids[:20], None), (ids[:10], contracts_mod.ATOM_TIMEOUT_RETRY_SECONDS),
                                  (ids[10:20], contracts_mod.ATOM_TIMEOUT_RETRY_SECONDS), (ids[20:40], None), (ids[40:], None)])
                self.assertTrue(any(row["stage"] == f"{failing_stage}_timeout_split" and row["split_blocks"] == 20
                                    for detail in progress for row in detail["active_batches"]))
                self.assertEqual(progress[-1]["verified_batches"], [2, 3])
                bundle = extract_bundle(document, job, [], checkpoint,
                                        lambda p, d: respond(p, d, fail=False), report_label="Report", on_progress=Mock())
                expected = [(failing_stage, ids[:10], None)]
                if failing_stage == "extract":
                    expected.append(("review", ids[:20], None))
                self.assertEqual(resumed, expected)
                self.assertEqual([row["chunk_id"] for row in bundle["reviews"]], ids)

    def test_chatgpt_request_deadline_raises_distinct_timeout(self):
        from subprocess import TimeoutExpired

        with patch.object(chatgpt, "codex_process", return_value=("codex", {})), patch.object(
            chatgpt.subprocess, "run", side_effect=TimeoutExpired("codex", 90)
        ) as run:
            with self.assertRaisesRegex(host.ModelTimeoutError, "90 秒"):
                chatgpt.generate("Return JSON.", {}, timeout=90)
        self.assertEqual(run.call_args.kwargs["timeout"], 90)

    def test_chatgpt_retrieval_expands_compact_atoms_before_validating(self):
        doc = ingest.parse_document(b"The unemployment rate was 4%.", "sources/001.txt")
        chunk, = doc["chunks"]
        job = {"parse_checksum": "compact-test"}
        state = dict(provider="chatgpt", phase="retrieve_queued",
                     ai_settings=dict(model_name="gpt-6-luna", reasoning_effort="max"))
        first = dict(reasons={"1": "Quantitative fact"}, evidence=[{
            "source_id": "n1", "claim": "The unemployment rate was 4%.",
            "subjects": ["unemployment"], "class": "水平数据", "why": "Observed level",
            "details": [], "relation_anchors": [],
        }])
        revised = dict(first["evidence"][0], why="Observed source rate")
        second = dict(reviews={"1": dict(reason="Checked against source",
                                        edits=[dict(op="add", atom=revised)])})
        with TemporaryDirectory() as scratch, patch.object(chatgpt, "local_mode", return_value=True), \
                patch.object(chatgpt, "check_login"), \
                patch.object(chatgpt, "generate", side_effect=[first, second]) as transport:
            generate = jobs_mod.job_generator(state, None)
            bundle = extract_bundle(doc, job, [], Path(scratch), generate, report_label="Report", on_progress=Mock())
        self.assertEqual(transport.call_count, 2)
        for invocation in transport.call_args_list:
            self.assertEqual(invocation.kwargs["model_name"], "gpt-6-luna")
            self.assertEqual(invocation.kwargs["reasoning_effort"], "max")
            self.assertEqual(list(invocation.args[1]["target"]), ["1"])
        schema = transport.call_args_list[0].kwargs["output_schema"]
        self.assertEqual(schema["properties"]["reasons"]["required"], ["1"])
        review_schema = transport.call_args_list[1].kwargs["output_schema"]
        self.assertEqual(review_schema["properties"]["reviews"]["required"], ["1"])
        self.assertEqual(transport.call_args_list[1].args[1]["numbers"]["n1"]["kept_by"], ["e1"])
        self.assertEqual(state["ai_settings"]["reasoning_effort"], "max")
        atom, = bundle["evidence"]
        self.assertEqual((atom["chunk_id"], atom["information_type"], atom["quote_start"]),
                         (chunk["chunk_id"], "事实数据", 0))
        self.assertEqual((atom["value"], atom["reference_period"]), ("4", "unknown"))
        self.assertEqual(atom["classification_reason"], "Observed source rate")
        self.assertEqual(bundle["reviews"][0]["final_ids"], [atom["id"]])

    def test_deepseek_retrieval_uses_same_compact_contract_and_review(self):
        doc = ingest.parse_document("阿联酋石油GDP增长4%。".encode(), "sources/001.txt")
        state = dict(provider="deepseek", phase="retrieve_queued", ai_settings=projects_mod.resolve_ai_settings("deepseek"))
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "变化数据")
        first = dict(reasons={"1": "数据"}, evidence=[dict(source_id="n1",
            claim="阿联酋石油GDP增长4%。", subjects=["石油GDP"],
            why="增速", details=[dict(field="geography", value="阿联酋")],
            relation_anchors=[], **{"class": code})])
        second = dict(reviews={"1": dict(reason="已核对", edits=[])})
        with TemporaryDirectory() as scratch, patch.object(host, "model", side_effect=[first, second]) as transport:
            generate = jobs_mod.job_generator(state, "test-key")
            self.assertTrue(protocol_mod.uses_compact_atom_protocol(generate))
            bundle = extract_bundle(doc, {"parse_checksum": "deepseek-compact"}, [], Path(scratch),
                                    generate, report_label="Report", on_progress=Mock())
            self.assertEqual(transport.call_count, 2)
            for call in transport.call_args_list:
                self.assertEqual(call.kwargs["api_key"], "test-key")
                self.assertNotIn("output_schema", call.kwargs)
                self.assertIn("taxonomy", call.args[1])
            self.assertEqual(transport.call_args_list[1].args[1]["numbers"]["n1"]["kept_by"], ["e1"])
            self.assertFalse(protocol_mod.uses_compact_atom_protocol(jobs_mod.job_generator(dict(state, phase="evidence_review"), "test-key")))
        atom, = bundle["evidence"]
        self.assertEqual((atom["quote_start"], atom["value_literal"], atom["value"], atom["geography"]),
                         (0, "4%", "4", "阿联酋"))

    def test_compact_review_unresolved_note_is_kept_without_retry(self):
        doc = ingest.parse_document(b"Policy was announced.", "sources/001.txt")
        state = dict(provider="deepseek", phase="retrieve_queued", ai_settings=projects_mod.resolve_ai_settings("deepseek"))
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "行动")
        atom = dict(source_id="1.1", claim="Policy was announced.", subjects=["policy"],
                    why="Announcement", details=[], relation_anchors=[], **{"class": code})
        calls = []
        def transport(_prompt, payload, **_options):
            if "first" not in payload:
                return dict(reasons={"1": "No claim captured"}, evidence=[])
            calls.append(payload)
            edits = ([dict(op="add", atom=atom)] if len(calls) > 1
                     else [dict(op="unresolved", reason="Policy announcement missing")])
            return dict(reviews={"1": dict(reason="Policy announcement", edits=edits)})
        with TemporaryDirectory() as scratch, patch.object(host, "model", side_effect=transport):
            bundle = extract_bundle(doc, {"parse_checksum": "review-outcome"}, [], Path(scratch),
                                    jobs_mod.job_generator(state, "test-key"), report_label="Report", on_progress=Mock())
        # A model's open question is disclosed for the researcher; it does not force another call.
        self.assertEqual(len(calls), 1)
        self.assertEqual(bundle["evidence"], [])
        self.assertEqual(bundle["reviews"][0]["unresolved"], ["Policy announcement missing"])

    def test_compact_optional_event_time_and_empty_candidate(self):
        text = "2026年12月6日发布政策。"
        doc = ingest.parse_document(text.encode(), "sources/001.txt")
        state = dict(provider="deepseek", phase="retrieve_queued", ai_settings=projects_mod.resolve_ai_settings("deepseek"))
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "行动")
        atom = dict(source_id="1.1", claim=text, subjects=["政策"],
                    why="政策发布", details=[dict(field="event_time", value="2026-12-06")],
                    relation_anchors=[], **{"class": code})
        # An empty candidate cannot enter the review ledger; the real claim stays.
        first = dict(reasons={"1": "政策发布"}, evidence=[atom, dict(atom, claim=" ")])
        calls = []
        def transport(_prompt, payload, **_options):
            calls.append(payload)
            if "first" not in payload:
                return first
            self.assertEqual(len(payload["first"]), 1)
            self.assertNotIn("event_time", payload["first"][0])
            self.assertTrue(payload.get("first_warnings"))
            corrected = dict(atom, details=[dict(field="event_time", value="2026年12月6日")])
            return dict(reviews={"1": dict(reason="原文时间",
                                            edits=[dict(op="add", atom=corrected)])})
        with TemporaryDirectory() as scratch, patch.object(host, "model", side_effect=transport):
            bundle = extract_bundle(doc, {"parse_checksum": "event-time"}, [], Path(scratch),
                                    jobs_mod.job_generator(state, "test-key"), report_label="Report", on_progress=Mock())
        self.assertEqual(len(calls), 2)
        accepted, = bundle["evidence"]
        self.assertEqual(accepted["event_time"], "2026年12月6日")
        self.assertEqual(accepted["summary"], text)

    def test_compact_unanchored_optional_date_is_not_published(self):
        doc = ingest.parse_document("6 December 2026: Policy announced.".encode(), "sources/001.txt")
        state = dict(provider="deepseek", phase="retrieve_queued", ai_settings=projects_mod.resolve_ai_settings("deepseek"))
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "行动")
        atom = dict(source_id="1.1", claim="Policy announced.", subjects=["policy"],
                    why="announcement", details=[dict(field="event_time", value="2026-12-06")],
                    relation_anchors=[], **{"class": code})
        first = dict(reasons={"1": "source claim"}, evidence=[atom])
        second = dict(reviews={"1": dict(reason="checked", edits=[dict(op="add", atom=atom)])})
        with TemporaryDirectory() as scratch, patch.object(host, "model", side_effect=[first, second]) as model:
            bundle = extract_bundle(doc, {"parse_checksum": "unknown-event-time"}, [], Path(scratch),
                                    jobs_mod.job_generator(state, "test-key"), report_label="Report", on_progress=Mock())
        self.assertEqual(model.call_count, 2)
        accepted, = bundle["evidence"]
        self.assertNotIn("event_time", accepted)
        self.assertIn("6 December 2026", accepted["quote"])

    def test_compact_atom_projects_semantics_and_preserves_qualitative_rating(self):
        text = "穆迪维持阿联酋Aa2主权信用评级。"
        doc = ingest.parse_document(text.encode(), "sources/001.txt")
        chunk, = doc["chunks"]
        payload = dict(target=[passes_mod.model_block(chunk)], adjacent=[], human_feedback=[], validation_feedback={})
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "客观状态")
        atom = dict(source_id="1.1", claim=text, subjects=["阿联酋评级"], why="信用评级",
                    details=[dict(field="value_literal", value="Aa2")], relation_anchors=[], edits=[],
                    **{"class": code})
        with patch.object(host, "model", return_value=dict(reasons={"1": "评级"}, evidence=[atom])):
            result = protocol_mod.compact_atom_call(contracts_mod.EXTRACT_PROMPT, payload, api_key="test-key",
                                           **projects_mod.resolve_ai_settings("deepseek"))
        accepted, = passes_mod.attach_candidates(result["evidence"], doc, {chunk["chunk_id"]: chunk}, "Report").values()
        self.assertNotIn("edits", accepted)
        self.assertNotIn("value_literal", accepted)
        self.assertIn("Aa2", accepted["summary"])
        self.assertIn("Aa2", accepted["quote"])
        self.assertEqual(validate.atom_issues(doc, accepted, chunk, {chunk["chunk_id"]: chunk}), [])

    def test_compact_extract_keeps_valid_peers_on_invalid_atom(self):
        blocks = [dict(chunk_id=key, location=key, kind="paragraph", text=text)
                  for key, text in (("a", "甲增长4%。"), ("b", "乙增长6%。"))]
        payload = dict(target=blocks, adjacent=[], human_feedback=[], validation_feedback={})
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "变化数据")
        valid = dict(source_id="n1", claim="甲增长4%。", subjects=["甲"],
                     why="增速", details=[], relation_anchors=[], **{"class": code})
        invalid = dict(valid, source_id="n99", claim="乙增长6%。", subjects=["乙"])
        with patch.object(host, "model", return_value=dict(reasons={"1": "数据", "2": "数据"},
                                                               evidence=[valid, invalid])):
            result = protocol_mod.compact_atom_call(contracts_mod.EXTRACT_PROMPT, payload, api_key="test-key",
                                           **projects_mod.resolve_ai_settings("deepseek"))
        self.assertEqual([row["chunk_id"] for row in result["evidence"]], ["a"])
        self.assertIn("unassigned first-pass atom", result["extraction_errors"]["b"])

    def test_compact_context_only_atom_does_not_discard_target_peers(self):
        target = dict(chunk_id="body", location="body/2", kind="paragraph", text="甲增长4%。")
        context = dict(chunk_id="heading", location="body/1", kind="paragraph", text="背景材料。")
        payload = dict(target=[target], adjacent=[target, context], human_feedback=[], validation_feedback={})
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "变化数据")
        atom = dict(source_id="n1", claim="甲增长4%。", subjects=["甲"],
                    why="增速", details=[], relation_anchors=["c1.1", "n1", "1.1"], **{"class": code})
        extra = dict(atom, source_id="c1.1", claim="背景材料。", relation_anchors=[])
        def transport(_prompt, data, **_options):
            self.assertEqual(list(data["target"]), ["1"])
            self.assertEqual(list(data["context"]), ["c1"])
            return dict(reasons={"1": "数据"}, evidence=[atom, extra])
        with patch.object(host, "model", side_effect=transport):
            result = protocol_mod.compact_atom_call(contracts_mod.EXTRACT_PROMPT, payload, api_key="test-key",
                                           **projects_mod.resolve_ai_settings("deepseek"))
        self.assertEqual([row["chunk_id"] for row in result["evidence"]], ["body"])
        self.assertEqual(result["extraction_errors"], {})
        self.assertEqual(result["evidence"][0]["relation_anchors"], [
            dict(chunk_id="heading", quote="背景材料。", quote_start=0),
            dict(chunk_id="body", quote="甲增长4%。", quote_start=0),
        ])
        with patch.object(host, "model", return_value=dict(reasons={"1": "数据"},
                                                               evidence=[dict(atom, relation_anchors=["n99"])])):
            invalid = protocol_mod.compact_atom_call(contracts_mod.EXTRACT_PROMPT, payload, api_key="test-key",
                                            **projects_mod.resolve_ai_settings("deepseek"))
        self.assertFalse(invalid["evidence"])
        self.assertIn("unknown supporting source ID", invalid["extraction_errors"]["body"])

    def test_compact_review_payload_omits_storage_fields_but_keeps_semantics(self):
        target = dict(chunk_id="body", location="body/2", kind="paragraph", text="甲增长4%。")
        candidate = dict(id="original-a", chunk_id="body", quote=target["text"], quote_start=0,
                         value_start=3, value="4", unit="%", value_literal="4%", summary="甲增长4%。",
                         subjects=["甲"], information_type="事实数据", information_subtype="变化数据",
                         classification_reason="重复解释", geography="unknown", reference_period="2026",
                         original_institution="甲机构", qualifier="约", attribute_tags=[], relation_anchors=[])
        payload = dict(chunks=[target], adjacent=[], first=[candidate], human_feedback=[],
                       validation_feedback={}, numeric_tokens={"1": dict(chunk_id="body", start=3, token="4%",
                                                                           evidence_ids=["original-a"])})
        def transport(_prompt, data, **_options):
            item, = data["first"]
            self.assertEqual(item["quote"], "1.1")
            self.assertEqual((item["value"], item["unit"], item["reference_period"], item["original_institution"],
                              item["qualifier"]), ("4", "%", "2026", "甲机构", "约"))
            self.assertTrue({"classification_reason", "value_start", "value_literal", "geography", "attribute_tags",
                             "information_type"}.isdisjoint(item))
            self.assertEqual(data["numbers"]["n1"]["kept_by"], ["e1"])
            return dict(reviews={"1": dict(reason="已核对", edits=[])})
        with patch.object(host, "model", side_effect=transport):
            result = protocol_mod.compact_atom_call(contracts_mod.REVIEW_PROMPT, payload, api_key="test-key",
                                           **projects_mod.resolve_ai_settings("deepseek"))
        self.assertIn("body", result["reviews"])

    def test_compact_recovers_missing_numeric_literal_only_when_unambiguous(self):
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "水平数据")
        for text, value, unit, expected in (
            ("甲为4%。", "4", "%", "4%"),
            ("非石油PMI回升至55.3。", "55.3", "unknown", "55.3"),
            ("甲为4%，乙也为4%。", "4", "%", None),
        ):
            with self.subTest(text=text):
                target = dict(chunk_id="body", location="body/1", kind="paragraph", text=text)
                payload = dict(target=[target], adjacent=[], human_feedback=[], validation_feedback={})
                atom = dict(source_id="1.1", claim=text, subjects=["指标"],
                            why="原文水平", details=[dict(field="value", value=value), dict(field="unit", value=unit)],
                            relation_anchors=[], **{"class": code})
                with patch.object(host, "model", return_value=dict(reasons={"1": "数据"}, evidence=[atom])):
                    result = protocol_mod.compact_atom_call(contracts_mod.EXTRACT_PROMPT, payload, api_key="test-key",
                                                   **projects_mod.resolve_ai_settings("deepseek"))
                if expected is None:
                    self.assertFalse(result["evidence"])
                    self.assertIn("ambiguous numeric occurrence", result["extraction_errors"]["body"])
                else:
                    actual, = result["evidence"]
                    self.assertEqual(actual["value_literal"], expected)
                    self.assertEqual(actual["value_start"], text.index(expected))

    def test_english_percent_uses_exact_number_id_and_printed_sign(self):
        text = "GDP decreased at an annual rate of 0.2 percent. Output changed -0.3 percent."
        target = dict(chunk_id="body", location="body/1", kind="paragraph", text=text)
        tokens = validate.numeric_spans(target)
        self.assertEqual([token for _, _, token in tokens], ["0.2 percent", "-0.3 percent"])
        self.assertFalse(validate.numeric_spans(dict(target, text="The survey contains 2 percentage categories.")))
        payload = dict(target=[target], adjacent=[], human_feedback=[], validation_feedback={})
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "变化数据")
        def transport(prompt, data, **_options):
            self.assertEqual([row["token"] for row in data["numbers"].values()],
                             ["0.2 percent", "-0.3 percent"])
            self.assertIn("Never add a minus sign", prompt)
            return dict(reasons={"1": "原文变化数据"}, evidence=[
                dict(source_id=key, claim=claim,
                     subjects=[subject], why="变化数据", details=[],
                     relation_anchors=[], **{"class": code})
                for key, claim, subject in (("n1", "GDP decreased 0.2 percent", "GDP"),
                                            ("n2", "Output changed -0.3 percent", "Output"))])
        with patch.object(host, "model", side_effect=transport):
            result = protocol_mod.compact_atom_call(contracts_mod.EXTRACT_PROMPT, payload, api_key="test-key",
                                           **projects_mod.resolve_ai_settings("deepseek"))
        self.assertEqual([(a["value"], a["unit"], a["value_literal"]) for a in result["evidence"]],
                         [("0.2", "%", "0.2 percent"), ("-0.3", "%", "-0.3 percent")])
        for atom in result["evidence"]:
            self.assertEqual(atom["value_start"], text.index(atom["value_literal"]))
            issues = []
            validate.check_numeric(atom | {"qualifier": None}, text, atom["quote_start"],
                                       atom["quote_start"] + len(atom["quote"]), issues.append, "paragraph")
            self.assertFalse(issues)
        issues = []
        validate.check_numeric(result["evidence"][0] | {"value": "-0.2", "qualifier": None},
                                   text, 0, len(text), issues.append, "paragraph")
        self.assertIn("numeric magnitude/sign mismatch", issues)

    def test_plain_visual_table_header_supplies_exact_unit(self):
        location = "word/document.xml/image 1/word/media/image.png"
        header_text = "行业 | 实际增加值（亿迪拉姆） | GDP占比\n"
        row_text = "建筑业 | 332 | —"
        header = dict(chunk_id="header", kind="visual_transcription", text=header_text,
                      location=f"{location}/chars 1-{len(header_text)}")
        row = dict(chunk_id="row", kind="visual_transcription", text=row_text,
                   location=f"{location}/chars {len(header_text)+1}-{len(header_text)+len(row_text)}")
        unit, anchor = validate.visual_column_unit(row, row_text.index("332"),
                                                      row_text.index("332")+3, {"header": header, "row": row})
        self.assertEqual(unit, "亿迪拉姆")
        self.assertEqual(header_text[anchor["quote_start"]:anchor["quote_start"]+len(unit)], unit)
        other = dict(header, location=location.replace("image 1", "image 2"))
        self.assertIsNone(validate.visual_column_unit(row, row_text.index("332"),
                                                         row_text.index("332")+3, {"header": other, "row": row}))

    def test_compact_numeric_atom_can_use_exact_sentence_from_selected_occurrence(self):
        text = "甲减少4%。乙达到4%。"
        doc = ingest.parse_document(text.encode(), "sources/001.txt")
        chunk, = doc["chunks"]
        state = dict(provider="chatgpt", phase="retrieve_queued", ai_settings=projects_mod.resolve_ai_settings("chatgpt"))
        atom = dict(source_id="n2", claim="乙达到4%。", subjects=["乙"],
                    why="原文水平", details=[], relation_anchors=[], **{"class": "水平数据"})

        def transport(_instructions, payload, **_options):
            if "first" not in payload:
                return dict(reasons={"1": "两个主体的数据"}, evidence=[atom])
            self.assertEqual(payload["numbers"]["n2"]["kept_by"], ["e1"])
            self.assertNotIn("kept_by", payload["numbers"]["n1"])
            review = _options["output_schema"]["properties"]["reviews"]["properties"]["1"]["properties"]
            operations = {row["properties"]["op"]["enum"][0]: row["properties"]
                          for row in review["edits"]["items"]["anyOf"]}
            self.assertEqual(operations["reject"]["id"]["enum"], ["e1"])
            self.assertEqual(operations["exclude_number"]["id"]["enum"], ["n1", "n2"])
            other = dict(atom, source_id="n1", claim="甲减少4%。", subjects=["甲"])
            return dict(reviews={"1": dict(reason="已复核", edits=[dict(op="add", atom=other)])})

        with TemporaryDirectory() as scratch, patch.object(chatgpt, "local_mode", return_value=True), \
                patch.object(chatgpt, "check_login"), patch.object(chatgpt, "generate", side_effect=transport):
            bundle = extract_bundle(doc, {"parse_checksum": "quote-by-number"}, [], Path(scratch),
                                    jobs_mod.job_generator(state, None), report_label="Report", on_progress=Mock())
        by_claim = {row["summary"]: row for row in bundle["evidence"]}
        self.assertEqual(by_claim["乙达到4%。"]["quote"], "乙达到4%。")
        self.assertEqual(by_claim["乙达到4%。"]["value_start"], text.rindex("4%"))
        self.assertEqual(by_claim["甲减少4%。"]["quote_start"], 0)
        self.assertTrue(all(row["chunk_id"] == chunk["chunk_id"] for row in by_claim.values()))

    def test_compact_excerpt_ids_restore_verbatim_quotes_and_context_anchors(self):
        text = "甲减少4%。乙达到4%。"
        target = dict(chunk_id="body", location="body/2", kind="paragraph", text=text)
        context = dict(chunk_id="heading", location="body/1", kind="heading", text="行业数据")
        payload = dict(target=[target], adjacent=[context], human_feedback=[], validation_feedback={})
        atom = dict(source_id="n2", claim="乙达到4%。", subjects=["乙"],
                    why="原文水平", details=[], relation_anchors=["c1.1"],
                    **{"class": next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "水平数据")})

        def transport(_instructions, data, *, output_schema, **_options):
            self.assertEqual(data["target"]["1"]["excerpts"], {"1.1": "甲减少4%。", "1.2": "乙达到4%。"})
            self.assertEqual(data["numbers"]["n2"]["excerpt"], "1.2")
            schema = output_schema["properties"]["evidence"]["items"]["properties"]
            self.assertEqual(schema["source_id"]["enum"], ["1.1", "1.2", "n1", "n2"])
            self.assertNotIn("quote", schema)
            self.assertNotIn("number", schema)
            self.assertEqual(schema["relation_anchors"]["items"]["enum"], ["1.1", "1.2", "c1.1", "n1", "n2"])
            self.assertEqual(list(data["context"]), ["c1"])
            return dict(reasons={"1": "两项指标"}, evidence=[atom])

        with patch.object(chatgpt, "generate", side_effect=transport):
            result = protocol_mod.compact_atom_call(contracts_mod.EXTRACT_PROMPT, payload, **projects_mod.resolve_ai_settings("chatgpt"))
        actual, = result["evidence"]
        self.assertEqual(actual["quote"], "乙达到4%。")
        self.assertEqual(actual["quote_start"], text.index("乙"))
        self.assertEqual(actual["value_start"], text.rindex("4%"))
        self.assertEqual(actual["relation_anchors"], [dict(chunk_id="heading", quote="行业数据", quote_start=0)])
        chart = "| 项目 | 3.2%；初值 |"
        self.assertEqual(list(contracts_mod.source_excerpts(chart, "visual_transcription")), [(0, chart)])

    def test_compact_review_restricts_choices_per_block_and_keeps_valid_peer(self):
        chunks = [dict(chunk_id=key, location=key, kind="paragraph", text=key) for key in ("a", "b")]
        payload = dict(chunks=chunks, adjacent=[], human_feedback=[], validation_feedback={},
                       first=[dict(id="original-a", chunk_id="a", quote="a")],
                       numeric_tokens={"1": dict(chunk_id="a", start=0, token="4%"),
                                       "2": dict(chunk_id="b", start=0, token="6%")})

        def transport(_instructions, _payload, *, output_schema, **_options):
            rows = output_schema["properties"]["reviews"]["properties"]
            first, second = (rows[key]["properties"] for key in ("1", "2"))
            def operations(row):
                return {item["properties"]["op"]["enum"][0]: item["properties"]
                        for item in row["edits"]["items"]["anyOf"]}
            first_ops, second_ops = operations(first), operations(second)
            self.assertEqual(first_ops["reject"]["id"]["enum"], ["e1"])
            self.assertNotIn("reject", second_ops)
            self.assertEqual(second_ops["add"]["atom"]["properties"]["source_id"]["enum"], ["2.1", "n2"])
            self.assertEqual(second_ops["exclude_number"]["id"]["enum"], ["n2"])
            valid = dict(reason="Checked", edits=[
                dict(op="exclude_number", id="n1", decision="metadata", reason="Local label"),
                dict(op="exclude_number", id="n2", decision="context_only", reason="Foreign label"),
                dict(op="exclude_number", id="n99", decision="metadata", reason="Unknown ID")])
            invalid = dict(valid, edits=[dict(op="reject", id="unlisted", reason="Invalid ID")])
            return {"reviews": {"1": valid, "2": invalid}}

        with patch.object(chatgpt, "generate", side_effect=transport):
            result = protocol_mod.compact_atom_call(contracts_mod.REVIEW_PROMPT, payload, **projects_mod.resolve_ai_settings("chatgpt"))
        self.assertEqual(list(result["reviews"]), ["a"])
        self.assertEqual(result["reviews"]["a"]["numbers"],
                         {"1": dict(decision="metadata", reason="Local label")})
        self.assertIn("unlisted", result["review_errors"]["b"])

    def test_compact_atoms_normalize_program_derivable_live_shapes(self):
        # Shapes recorded in live DeepSeek runs that the host can settle from the source itself.
        text = "银行业总资产超过5.815万亿迪拉姆。阿联酋与中国贸易增长。"
        target = dict(chunk_id="body", location="body/1", kind="paragraph", text=text)
        payload = dict(chunks=[target], adjacent=[], human_feedback=[], validation_feedback={},
                       first=[dict(id="original", chunk_id="body", quote="阿联酋与中国贸易增长。",
                                   quote_start=text.index("阿联酋"), summary="贸易增长")],
                       numeric_tokens={"1": dict(chunk_id="body", start=text.index("5.815"), token="5.815万亿迪拉姆")})
        level = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "水平数据")
        money = dict(source_id="n1", claim="银行业总资产超过5.815万亿迪拉姆", subjects=["银行业总资产"],
                     why="水平", relation_anchors=["e1"], **{"class": level}, details=[
                         {"field": "unit", "value": "迪拉姆", "qualifier": "超过"},
                         {"field": "geography", "value": "阿联酋"}, {"field": "geography", "value": "阿联酋"}])
        trade = dict(source_id="1.2", claim="阿联酋与中国贸易增长", subjects=["贸易"], why="趋势", relation_anchors=[],
                     details=[{"field": "geography", "value": "阿联酋"}, {"field": "geography", "value": "中国"}],
                     **{"class": next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "变化数据")})
        response = {"reviews": {"1": dict(reason="Checked", edits=[dict(op="add", atom=money), dict(op="add", atom=trade)])}}
        with patch.object(host, "model", return_value=response):
            result = protocol_mod.compact_atom_call(contracts_mod.REVIEW_PROMPT, payload, api_key="test-key",
                                           **projects_mod.resolve_ai_settings("deepseek"))
        self.assertEqual(result["review_errors"], {})
        first, second = result["reviews"]["body"]["add"]
        self.assertEqual((first["unit"], first["qualifier"], first["geography"]), ("万亿迪拉姆", "超过", "阿联酋"))
        self.assertEqual(first["relation_anchors"], [dict(chunk_id="body", quote="阿联酋与中国贸易增长。",
                                                          quote_start=text.index("阿联酋"))])
        self.assertEqual(second["geography"], "阿联酋、中国")
        with patch.object(host, "model", return_value={"reviews": {"1": {"reason": "No change"}}}):
            result = protocol_mod.compact_atom_call(contracts_mod.REVIEW_PROMPT, payload, api_key="test-key",
                                           **projects_mod.resolve_ai_settings("deepseek"))
        self.assertEqual((result["review_errors"], result["reviews"]["body"]["add"]), ({}, []))

    def test_repeated_value_literal_names_its_number_ids(self):
        # Live shape: an excerpt prints 3.0% twice and the model cites the excerpt, not a number ID.
        text = "一季度GDP增长3.0%，制造业收缩3.0%。"
        target = dict(chunk_id="body", location="body/1", kind="paragraph", text=text)
        payload = dict(chunks=[target], adjacent=[], human_feedback=[], validation_feedback={}, first=[],
                       numeric_tokens={"1": dict(chunk_id="body", start=text.index("3.0%"), token="3.0%"),
                                       "2": dict(chunk_id="body", start=text.rindex("3.0%"), token="3.0%")})
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "变化数据")
        atom = dict(source_id="1.1", claim="一季度GDP增长3.0%", subjects=["GDP"], why="增速", relation_anchors=[],
                    details=[{"field": "value", "value": "3.0"}, {"field": "unit", "value": "%"},
                             {"field": "value_literal", "value": "3.0%"}], **{"class": code})
        response = {"reviews": {"1": dict(reason="Checked", edits=[dict(op="add", atom=atom)])}}
        with patch.object(host, "model", return_value=response):
            result = protocol_mod.compact_atom_call(contracts_mod.REVIEW_PROMPT, payload, api_key="test-key",
                                           **projects_mod.resolve_ai_settings("deepseek"))
        self.assertIn("occurs more than once in excerpt 1.1; use its exact number ID (n1 or n2)",
                      result["review_errors"]["body"])

    def test_missing_first_pass_reason_is_rechecked_not_retried(self):
        doc = ingest.parse_document(b"Policy was announced.", "sources/001.txt")
        state = dict(provider="deepseek", phase="retrieve_queued", ai_settings=projects_mod.resolve_ai_settings("deepseek"))
        atom = dict(source_id="1.1", claim="Policy was announced.", subjects=["policy"], why="Announcement",
                    details=[], relation_anchors=[],
                    **{"class": next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "行动")})
        reviews = []
        def transport(_prompt, payload, **_options):
            if "first" not in payload:
                return dict(reasons={}, evidence=[atom])
            reviews.append(payload)
            return dict(reviews={"1": dict(reason="Checked", edits=[])})
        with TemporaryDirectory() as scratch, patch.object(host, "model", side_effect=transport):
            bundle = extract_bundle(doc, {"parse_checksum": "missing-reason"}, [], Path(scratch),
                                    jobs_mod.job_generator(state, "test-key"), report_label="Report", on_progress=Mock())
        self.assertEqual(len(reviews), 1)
        self.assertIn("首轮未给出理由", reviews[0]["first_warnings"]["1"])
        self.assertEqual([row["summary"] for row in bundle["evidence"]], ["Policy was announced."])

    def test_compact_review_routes_sibling_block_edits_to_their_owner(self):
        chunks = [dict(chunk_id=key, location=key, kind="paragraph", text=text)
                  for key, text in (("a", "甲增长4%。"), ("b", "乙增长6%。"))]
        payload = dict(chunks=chunks, adjacent=[], human_feedback=[], validation_feedback={},
                       first=[dict(id="original-a", chunk_id="a", quote="甲增长4%。"),
                              dict(id="original-b", chunk_id="b", quote="乙增长6%。")],
                       numeric_tokens={"1": dict(chunk_id="a", start=3, token="4%"),
                                       "2": dict(chunk_id="b", start=3, token="6%")})
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "变化数据")
        atom = dict(source_id="n2", claim="乙增长6%。", subjects=["乙"], why="增速",
                    details=[], relation_anchors=[], **{"class": code})
        response = {"reviews": {
            "1": dict(reason="Checked", edits=[
                dict(op="reject", id="e2", reason="Wrong claim"),
                dict(op="exclude_number", id="n2", decision="metadata", reason="Label"),
                dict(op="add", atom=atom)]),
            "2": dict(reason="Checked", edits=[])}}
        with patch.object(host, "model", return_value=response):
            result = protocol_mod.compact_atom_call(contracts_mod.REVIEW_PROMPT, payload, api_key="test-key",
                                           **projects_mod.resolve_ai_settings("deepseek"))
        self.assertEqual(result["review_errors"], {})
        self.assertEqual((result["reviews"]["a"]["reject"], result["reviews"]["a"]["numbers"],
                          result["reviews"]["a"]["add"]), ({}, {}, []))
        self.assertEqual(result["reviews"]["b"]["reject"], {"original-b": "Wrong claim"})
        self.assertEqual(result["reviews"]["b"]["numbers"], {"2": dict(decision="metadata", reason="Label")})
        self.assertEqual([row["chunk_id"] for row in result["reviews"]["b"]["add"]], ["b"])

    def test_compact_review_context_only_addition_preserves_target_edits(self):
        target = dict(chunk_id="body", location="body/2", kind="paragraph", text="甲增长4%。")
        context = dict(chunk_id="adjacent", location="body/1", kind="paragraph", text="乙增长6%。")
        payload = dict(chunks=[target], adjacent=[context], human_feedback=[], validation_feedback={},
                       first=[], numeric_tokens={"1": dict(chunk_id="body", start=3, token="4%")})
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "变化数据")
        atom = dict(source_id="n1", claim="甲增长4%。", subjects=["甲"], why="增速",
                    details=[], relation_anchors=[], **{"class": code})
        foreign = dict(atom, source_id="c1.1", claim="乙增长6%。", subjects=["乙"])
        def review(extra):
            return {"reviews": {"1": dict(reason="Checked", edits=[
                dict(op="add", atom=atom), dict(op="add", atom=extra)])}}
        with patch.object(host, "model", return_value=review(foreign)):
            result = protocol_mod.compact_atom_call(contracts_mod.REVIEW_PROMPT, payload, api_key="test-key",
                                           **projects_mod.resolve_ai_settings("deepseek"))
        self.assertEqual(result["review_errors"], {})
        self.assertEqual([row["chunk_id"] for row in result["reviews"]["body"]["add"]], ["body"])
        with patch.object(host, "model", return_value=review(dict(foreign, source_id="c99.1"))):
            result = protocol_mod.compact_atom_call(contracts_mod.REVIEW_PROMPT, payload, api_key="test-key",
                                           **projects_mod.resolve_ai_settings("deepseek"))
        self.assertIn("atom must belong", result["review_errors"]["body"])

    def test_retrieval_preserves_percent_range_and_anchors_printed_units(self):
        passages = [
            ("非石油PMI已回升至55.3", "55.3", "55.3", None, "unknown", None),
            ("该指数本月读数为112.4", "112.4", "112.4", None, "unknown", None),
            ("预计通胀为1.7%—1.8%", "1.7%—1.8%", "1.7—1.8", "%", "%", None),
            ("赤字占GDP的0.7%", "0.7%", "0.7", "占GDP的%", "%", None),
            ("相当于全国GDP的3%—4%", "3%—4%", "3—4", "全国GDP的百分比", "%", None),
            ("石油日产能预计达到500万桶", "500万桶", "500", "桶/日", "万桶/日", "日产能"),
            ("累计降息50个基点。", "50个基点", "50", "基点", "基点", None),
        ]
        for passage, literal, value, unit, expected, anchor in passages:
            with self.subTest(passage=passage):
                doc = ingest.parse_document(passage.encode(), "sources/report.txt")
                chunk, = doc["chunks"]
                cid = chunk["chunk_id"]
                raw = dict(chunk_id=cid, quote=passage, summary=passage, subjects=["指标"],
                           information_subtype="水平数据", information_type="事实数据", classification_reason="原文数值",
                           reference_period="unknown", value=value, unit=unit, value_literal=literal)
                original = {cid: chunk}
                if anchor:
                    raw["relation_anchors"] = [dict(chunk_id=cid, quote=anchor)]
                atom, = passes_mod.attach_candidates([raw], doc, original, "Report").values()
                self.assertEqual(atom["unit"], expected)
                self.assertEqual([row["quote"] for row in atom["relation_anchors"]], [anchor] if anchor else [])
                self.assertEqual(validate.atom_issues(doc, atom, chunk, original), [])
                if expected == "unknown":
                    self.assertTrue(validate.atom_issues(doc, dict(atom, unit="美元"), chunk, original))
                if "—" in literal:
                    self.assertEqual([item[2] for item in validate.numeric_spans(chunk)], [literal])
                    partial = dict(atom, value_literal="1.7%", value="1.7")
                    self.assertTrue(validate.atom_issues(doc, partial, chunk, original))

    def test_unit_without_value_is_normalized_without_hiding_numeric_anchor_errors(self):
        text = "产量小幅增长。另有4%的增幅。"
        doc = ingest.parse_document(text.encode(), "sources/report.txt")
        chunk, = doc["chunks"]
        cid = chunk["chunk_id"]
        raw = dict(chunk_id=cid, quote="产量小幅增长。", summary="产量小幅增长。",
                   subjects=["产量"], information_type=contracts_mod.ATOM_PRIMARY_TYPES["客观状态"], information_subtype="客观状态",
                   classification_reason="原文定性描述", unit="%")
        visible = {cid: chunk}
        atom, = passes_mod.attach_candidates([raw], doc, visible, "Report").values()
        self.assertIsNone(atom["value"])
        self.assertIsNone(atom["unit"])
        self.assertEqual(validate.atom_issues(doc, atom, chunk, visible), [])
        # A numeric anchor with no value must still fail the unchanged validator.
        invalid = dict(raw, quote="另有4%的增幅。", summary="另有4%的增幅。", value_literal="4%")
        atom, = passes_mod.attach_candidates([invalid], doc, visible, "Report").values()
        self.assertIn("invalid qualitative value anchor", validate.atom_issues(doc, atom, chunk, visible))

    def test_bare_index_unit_is_not_invented_but_explicit_unit_is_preserved(self):
        for text, literal, unit, expected in (
            ("8月非石油PMI回升至55.3。", "55.3", "点", "unknown"),
            ("指数升至112.4。", "112.4", "指数点", "unknown"),
            ("PMI回升至55.3点。", "55.3点", "点", "点"),
            ("石油产量为55.3。", "55.3", "点", "点"),
        ):
            with self.subTest(text=text):
                doc = ingest.parse_document(text.encode(), "sources/report.txt")
                chunk, = doc["chunks"]
                cid = chunk["chunk_id"]
                raw = dict(chunk_id=cid, quote=text, summary=text, subjects=["指标"],
                           information_subtype="水平数据", information_type="事实数据", classification_reason="原文数值",
                           reference_period="unknown", value="112.4" if "112.4" in text else "55.3",
                           unit=unit, value_literal=literal)
                atom, = passes_mod.attach_candidates([raw], doc, {cid: chunk}, "Report").values()
                self.assertEqual(atom["unit"], expected)
                issues = validate.atom_issues(doc, atom, chunk, {cid: chunk})
                if "石油产量" in text:
                    self.assertIn("unit not supported by literal/quoted unit context", issues)
                else:
                    self.assertEqual(issues, [])

    def test_compact_word_visuals_preserve_original_rows_and_same_column_units(self):
        root = Path(__file__).resolve().parents[1]
        key, raw = word_fixture()
        adapter = json.loads((root / "tests" / "fixtures" / "word-visuals.json").read_text(encoding="utf-8"))[key]
        compact = ingest.parse_document(raw, key, adapter)
        self.assertEqual(compact["source_hash"], common.digest(raw))
        self.assertEqual(compact["parse_version"], "docx-6")
        validate.validate_parse(compact)

        def figures(document):
            grouped = {}
            for chunk in document["chunks"]:
                if chunk["kind"] == "visual_transcription":
                    location = common.visual_location(chunk["location"])
                    grouped[location] = grouped.get(location, "") + chunk["text"]
            return grouped

        self.assertEqual(figures(compact), {image["location"]: image["text"] for image in adapter["images"] if image["status"] == "transcribed"})
        compact_counts = [len(validate.numeric_spans(row)) for row in compact["chunks"]
                          if row["kind"] == "visual_transcription"]
        self.assertLessEqual(max(compact_counts), 18)

        location = "word/document.xml/image 1/word/media/image.png"
        header_text = "| 年份 | 实际增加值（亿迪拉姆） | 备注 |\n| --- | --- | --- |\n"
        row_text = "| 2026 | 4730 | 12 |"
        header = dict(chunk_id="header", kind="visual_transcription", text=header_text,
                      location=f"{location}/chars 1-{len(header_text)}")
        data = dict(chunk_id="data", kind="visual_transcription", text=row_text,
                    location=f"{location}/chars {len(header_text)+1}-{len(header_text)+len(row_text)}")
        visible = {"header": header, "data": data}
        unit, anchor = validate.visual_column_unit(data, row_text.index("4730"),
                                                      row_text.index("4730") + 4, visible)
        self.assertEqual(unit, "亿迪拉姆")
        self.assertEqual(header_text[anchor["quote_start"]:][:len(unit)], unit)
        self.assertIsNone(validate.visual_column_unit(data, row_text.index("12"),
                                                         row_text.index("12") + 2, visible))
        repeated_text = "| 率 | 12 | 12 |"
        repeated = dict(data, text=repeated_text)
        visible = {"data": repeated}
        document = dict(source="sources/report.docx", source_hash="fixture", chunks=[repeated])
        last_cell = repeated_text.rindex("12")
        raw = dict(chunk_id="data", quote="12", summary="该期数值为12", subjects=["指标"],
                   information_subtype="水平数据", information_type="事实数据", classification_reason="原图数值",
                   reference_period="unknown", value="12", value_literal="12", value_start=last_cell)
        atom, = passes_mod.attach_candidates([raw], document, visible, "Report").values()
        self.assertEqual((atom["quote_start"], atom["value_start"], atom["unit"]),
                         (last_cell, last_cell, "unknown"))
        self.assertEqual(validate.atom_issues(document, atom, repeated, visible), [])

    def test_bare_chart_unit_normalizes_only_when_source_does_not_support_it(self):
        location = "word/document.xml/image 1/word/media/image.png"
        for text, unit, anchors, expected in (
            ("实际GDP增速 | 4.3", "%", [], "unknown"),
            ("实际GDP增速 | 4.3%", "%", [], "%"),
            ("单位：%\n实际GDP增速 | 4.3", "%", ["%"], "%"),
        ):
            with self.subTest(text=text):
                chunk = dict(chunk_id="chart", kind="visual_transcription", text=text,
                             location=f"{location}/chars 1-{len(text)}")
                doc = dict(source="sources/report.docx", source_hash="fixture", chunks=[chunk])
                quote = text.splitlines()[-1]
                literal = "4.3%" if quote.endswith("%") else "4.3"
                raw = dict(chunk_id="chart", quote=quote, summary="实际GDP增速为4.3",
                           subjects=["实际GDP"], information_subtype="水平数据", information_type="事实数据",
                           classification_reason="原图数值", reference_period="unknown", value="4.3",
                           value_literal=literal, unit=unit,
                           relation_anchors=[dict(chunk_id="chart", quote=anchor) for anchor in anchors])
                atom, = passes_mod.attach_candidates([raw], doc, {"chart": chunk}, "Report").values()
                self.assertEqual(atom["unit"], expected)
                self.assertEqual(validate.atom_issues(doc, atom, chunk, {"chart": chunk}), [])
                self.assertIn("missing subject labels",
                              validate.atom_issues(doc, dict(atom, subjects=[]), chunk, {"chart": chunk}))

    def test_compact_numeric_repair_keeps_reviewed_evidence_and_requests_only_missing_number(self):
        doc = ingest.parse_document(b"A was 4% and B was 6%.", "sources/001.txt")
        job = {"parse_checksum": "numeric-repair-test"}
        state = dict(provider="chatgpt", phase="retrieve_queued", ai_settings=projects_mod.resolve_ai_settings("chatgpt"))
        atoms = [dict(source_id=f"n{index}", claim=f"{subject} was {rate}%.",
                      subjects=[subject], why="Observed rate", **{"class": "水平数据"})
                 for index, (subject, rate) in enumerate((("A", 4), ("B", 6)), 1)]

        def transport(_prompt, payload, **_options):
            if "first" not in payload:
                return {"reasons": {"1": "Two rates"}, "evidence": atoms}
            if "numeric_only" not in payload:
                old = next(row for row in payload["first"] if row["value"] == "6")
                self.assertEqual(payload["numbers"]["n2"]["kept_by"], [old["id"]])
                return {"reviews": {"1": dict(reason="B needs revision",
                                               edits=[dict(op="reject", id=old["id"], reason="Revise B")])}}
            self.assertEqual(payload["numeric_only"], ["1"])
            self.assertEqual(payload["first"], [])
            self.assertEqual(list(payload["numbers"]), ["n1"])
            corrected = dict(atoms[1], claim="B's reported rate was 6%.")
            corrected.pop("source_id")
            self.assertNotIn("source_id", _prompt)
            self.assertNotIn("outcome", _prompt)
            return {"numbers": {"n1": corrected}}

        with TemporaryDirectory() as scratch, patch.object(chatgpt, "local_mode", return_value=True), \
                patch.object(chatgpt, "check_login"), \
                patch.object(chatgpt, "generate", side_effect=transport) as model:
            bundle = extract_bundle(doc, job, [], Path(scratch), jobs_mod.job_generator(state, None),
                                    report_label="Report", on_progress=Mock())
        self.assertEqual(model.call_count, 3)
        self.assertEqual({atom["summary"] for atom in bundle["evidence"]},
                         {"A was 4%.", "B's reported rate was 6%."})

    def test_numeric_repair_preserves_corrected_same_id_and_receipts(self):
        doc = ingest.parse_document(b"A was 4%, B was 6%, C was 8%, D was 9%.", "sources/001.txt")
        state = dict(provider="deepseek", phase="retrieve_queued", ai_settings=projects_mod.resolve_ai_settings("deepseek"))
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "水平数据")
        atoms = [dict(source_id=f"n{index}", claim=f"{subject} was {rate}%.", subjects=[subject],
                      why="Observed rate", details=[], relation_anchors=[], **{"class": code})
                 for index, (subject, rate) in enumerate((("A", 4), ("B", 6), ("C", 8), ("D", 9)), 1)]
        review_calls = []
        def transport(_prompt, payload, **_options):
            if "first" not in payload:
                return dict(reasons={"1": "Four rates"}, evidence=atoms)
            review_calls.append(payload)
            if "numeric_only" not in payload:
                if len(review_calls) <= 2:
                    raise host.InvalidModelOutput("Simulated semantic response format error")
                self.assertEqual(len(review_calls), 3)
                b, c, d = (next(row for row in payload["first"] if row["value"] == value) for value in ("6", "8", "9"))
                return dict(reviews={"1": dict(reason="Revise B, C and D", edits=[
                            dict(op="reject", id=b["id"], reason="Refine B"),
                            dict(op="reject", id=c["id"], reason="Refine C"),
                            dict(op="reject", id=d["id"], reason="Refine D"),
                            dict(op="add", atom=dict(atoms[1], why="Corrected B"))])})
            self.assertNotIn("source_id", _prompt)
            self.assertNotIn("outcome", _prompt)
            self.assertNotIn("kept_by", payload["numbers"]["n1"])
            if len(review_calls) == 4:
                self.assertEqual([v["token"] for v in payload["numbers"].values()], ["8%", "9%"])
                corrected = dict(atoms[2], why="Corrected C")
                corrected.pop("source_id")
                return dict(numbers={"n1": corrected, "n2": {"decision": "include"},
                                     "n99": {"decision": "metadata", "reason": "unrequested"}})
            self.assertEqual([v["token"] for v in payload["numbers"].values()], ["9%"])
            self.assertIn("return direct atom fields", payload["fix"]["1"])
            corrected = dict(atoms[3], why="Corrected D")
            corrected.pop("source_id")
            return dict(numbers={"n1": corrected})
        with TemporaryDirectory() as scratch, patch.object(host, "model", side_effect=transport):
            bundle = extract_bundle(doc, {"parse_checksum": "same-id-repair"}, [], Path(scratch),
                                    jobs_mod.job_generator(state, "test-key"), report_label="Report", on_progress=Mock())
        self.assertEqual(len(review_calls), 5)
        by_value = {row["value"]: row for row in bundle["evidence"]}
        self.assertEqual(set(by_value), {"4", "6", "8", "9"})
        self.assertEqual(by_value["6"]["classification_reason"], "Corrected B")
        self.assertEqual(by_value["8"]["classification_reason"], "Corrected C")
        self.assertEqual(by_value["9"]["classification_reason"], "Corrected D")
        self.assertFalse(bundle["reviews"][0].get("rejected_candidates"))

    def test_chatgpt_passes_output_schema_to_cli(self):
        schema = {"type": "object", "properties": {"answer": {"type": "string"}},
                  "required": ["answer"], "additionalProperties": False}
        def run(args, **options):
            path = Path(options["cwd"]) / args[args.index("--output-schema") + 1]
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), schema)
            events = [{"type": "item.completed", "item": {"type": "agent_message", "text": '{"answer":"ok"}'}},
                      {"type": "turn.completed"}]
            return Mock(returncode=0, stdout="\n".join(map(json.dumps, events)))
        with patch.object(chatgpt, "codex_process", return_value=("codex", {})), patch.object(
            chatgpt.subprocess, "run", side_effect=run
        ):
            self.assertEqual(chatgpt.generate("Return JSON.", {}, output_schema=schema), {"answer": "ok"})

    def test_compact_review_cannot_discard_every_anchored_figure_as_context(self):
        doc = ingest.parse_document(b"A was 4% and B was 6%.", "sources/001.txt")
        job = {"parse_checksum": "compact-numbers-test"}
        state = dict(provider="chatgpt", phase="retrieve_queued", ai_settings=projects_mod.resolve_ai_settings("chatgpt"))
        def transport(_prompt, payload, **_options):
            if "first" not in payload:
                return dict(reasons={"1": "Two reported rates"}, evidence=[{
                    "source_id": f"n{index}", "claim": f"{subject} was {number}%.",
                    "subjects": [subject], "class": "水平数据", "why": "Observed rate",
                    "details": [], "relation_anchors": [],
                } for index, (subject, number) in enumerate((("A", 4), ("B", 6)), 1)])
            return dict(reviews={"1": dict(reason="Discard the rates", edits=[
                *[dict(op="reject", id=row["id"], reason="Context only") for row in payload["first"]],
                *[dict(op="exclude_number", id=key, decision="context_only", reason="Context only")
                  for key in payload.get("numbers", {})]])})
        with TemporaryDirectory() as scratch, patch.object(chatgpt, "local_mode", return_value=True), \
                patch.object(chatgpt, "check_login"), patch.object(chatgpt, "generate", side_effect=transport):
            with self.assertRaisesRegex(passes_mod.BatchReviewError, "移除了本块所有已定位的数值证据"):
                extract_bundle(doc, job, [], Path(scratch), jobs_mod.job_generator(state, None),
                               report_label="Report", on_progress=Mock())

    def test_first_pass_validation_is_supplied_before_review(self):
        document = ingest.parse_document(b"Sales reached 4%.", "sources/001.txt")
        chunk, = document["chunks"]
        job = {"parse_checksum": "test-parse"}
        def generate(_instructions, payload):
            if "target" in payload:
                atom = dict(chunk_id=chunk["chunk_id"], quote=chunk["text"], summary="Sales reached 4%",
                            subjects=["sales"], indicator="sales", information_type="invalid", information_subtype="水平数据",
                            classification_reason="numeric claim", value="4", unit="%", value_literal="4%", reference_period="unknown")
                return {"reasons": {chunk["chunk_id"]: "Data"}, "evidence": [atom]}
            candidate, = payload["first"]
            self.assertIn("missing/invalid primary class", payload["candidate_issues"][candidate["id"]])
            replacement = dict(candidate, information_type="事实数据")
            replacement.pop("id")
            return {"reviews": {chunk["chunk_id"]: {"reason": "Corrected classification", "reject": {candidate["id"]: "Invalid class"},
                                "add": [replacement], "numbers": {}}}}
        with TemporaryDirectory() as scratch:
            bundle = extract_bundle(document, job, [], Path(scratch), generate, report_label="Report", on_progress=Mock())
        self.assertEqual(bundle["evidence"][0]["information_type"], "事实数据")

    def test_local_batch_failure_does_not_discard_other_batches(self):
        document = ingest.parse_document(b"\n".join([b"Publication credits"] * 45), "sources/001.txt")
        chunks = document["chunks"]
        job = {"parse_checksum": "test-parse"}
        failed = chunks[0]["chunk_id"]
        reviewed = set()
        def generate(_instructions, payload):
            if "target" in payload:
                rows = payload["target"]
                return {"evidence": [], "reasons": {r["chunk_id"]: "Out of scope" for r in rows
                                                      if r["chunk_id"] != failed}}
            reviewed.update(r["chunk_id"] for r in payload["chunks"])
            return {"reviews": {r["chunk_id"]: {"reason": "Checked", "reject": {}, "add": [], "numbers": {}}
                                for r in payload["chunks"]}}
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "2"}), \
                patch.object(contracts_mod, "ATOM_OUTPUT_TOKENS", 20 * batches_mod.atom_output_estimate({"text": "Publication credits"}, 0)):
            checkpoint = Path(scratch) / "checkpoints"
            records = batches_mod.atom_checkpoint(checkpoint, job, [], generate, "Report")
            with self.assertRaises(passes_mod.BatchReviewError):
                extract_bundle(document, job, [], checkpoint, generate, report_label="Report", on_progress=Mock())
            self.assertEqual(reviewed, {r["chunk_id"] for r in chunks[20:]})
            self.assertEqual(len(common.load_record(records / "20.json")["accepted"]), 20)
            self.assertEqual(len(common.load_record(records / "40.json")["accepted"]), 5)

    def test_long_request_flushes_actual_progress(self):
        from time import sleep
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder=staged_project("alice","Progress",[("source.txt",b"Report")],False)
            state=projects_mod.read_project(folder)
            state.update(retrieve_run="progress", feedback=[], correct=[])
            observed=[]
            def model(prompt,payload):
                if "extraction pass" in prompt:
                    sleep(.6)
                    current=projects_mod.read_project(folder)["progress"]["documents"]["sources/001.txt"]
                    observed.append(current["active_batches"][0]["stage"])
                    return {"evidence":[],"reasons":{row["chunk_id"]:"Title" for row in payload["target"]}}
                return {"reviews":{row["chunk_id"]:{"reason":"Checked","reject":{},"add":[],"numbers":{}} for row in payload["chunks"]}}
            batches_mod.retrieve_job(folder,state,model)
            self.assertEqual(observed,["first_pass"])
            document = projects_mod.read_project(folder)["progress"]["documents"]["sources/001.txt"]
            self.assertEqual(document["stage"], "done")
            self.assertEqual(document["verified_batches"], [1])
            self.assertEqual(document["batch_ranges"], [{"batch": 1, "block_start": 1, "block_end": 1}])

    def test_retrieval_progress_shows_each_source_and_current_review_step(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(jobs_mod.BackgroundWorker, "submit"):
            folder = intake_fixture("Progress", [("first.txt", b"First report"), ("second.txt", b"Second report")],
                                False, provider="chatgpt")
            state = projects_mod.read_project(folder)
            state.update(phase="retrieve_queued", progress={"done": 1, "total": 2, "stage": "scan",
                "documents": {"sources/001.txt": {"stage": "done"},
                              "sources/002.txt": {"stage": "second_missing", "batch": 2, "batches": 3,
                                                  "block_start": 9, "block_end": 16, "blocks": 20,
                                                  "missing": 2, "attempt": 1}}})
            projects_mod.save(folder / "state.json", state)
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "intake/"+folder.name
            ui.run()
            self.assertFalse(ui.exception)
            lines = [text.value for text in ui.text]
            self.assertTrue(any("first.txt · 本次相关信息校验完成" in line for line in lines))
            self.assertTrue(any("second.txt · 第 2 / 3 批 · 原文块 9–16 / 20 · 第二轮补查遗漏" in line
                                and "2 块待补查" in line for line in lines))

            old_batch = state["progress"]["documents"]["sources/002.txt"]
            state["progress"]["documents"]["sources/002.txt"] = {
                "stage": "batches", "completed_batches": 1, "batches": 3,
                "active_batches": [old_batch, dict(old_batch, stage="validate_batch", batch=3,
                                                  block_start=17, block_end=20, missing=0)],
            }
            projects_mod.save(folder / "state.json", state)
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(any(item.proto.text == "已校验 1 / 3 批" for item in ui.get("progress")))
            lines = [text.value for text in ui.text]
            self.assertIn("second.txt · 第 3 / 3 批 · 原文块 17–20 / 20 · 校验引文、数值及出处", lines)

            state["progress"]["documents"]["sources/002.txt"].update(
                blocks=20, batch_ranges=[dict(batch=1, block_start=1, block_end=8),
                                        dict(batch=2, block_start=9, block_end=16),
                                        dict(batch=3, block_start=17, block_end=20)],
                verified_batches=[1], failed_batches=[])
            projects_mod.save(folder / "state.json", state)
            ui.run()
            self.assertFalse(ui.exception)
            self.assertIn("second.txt", [row.label for row in ui.expander])
            self.assertEqual([row.proto.text for row in ui.get("progress")],
                             ["已验收 1 / 2 份资料", "已校验 1 / 3 批"])

    def test_extraction_page_tracks_all_batches_and_hides_unavailable_actions(self):
        from bs4 import BeautifulSoup
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(jobs_mod.BackgroundWorker, "submit"):
            folder = intake_fixture("Progress", [("report.txt", b"Report")], False, provider="chatgpt")
            state = projects_mod.read_project(folder)
            document = dict(stage="batches", blocks=6, batches=3, completed_batches=1,
                            batch_ranges=[dict(batch=n, block_start=2*n-1, block_end=2*n) for n in (1, 2, 3)],
                            verified_batches=[2], failed_batches=[],
                            active_batches=[dict(batch=1, stage="second_missing", missing=1, attempt=2)])
            state.update(phase="retrieve_queued", progress=dict(stage="scan", done=0, total=1,
                         documents={"sources/001.txt": document}))
            path = folder / "state.json"
            projects_mod.save(path, state)
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "intake/"+folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertNotIn("返回新建项目", [button.label for button in ui.button])
            self.assertFalse(any("项目资料" in row.value for row in ui.markdown))
            self.assertEqual([row.proto.text for row in ui.get("progress")], ["已校验 1 / 3 批"])
            self.assertIn("共 6 个原文块 · 分 3 批处理 · 1 批处理中 · 1 批排队", [row.value for row in ui.caption])

            def batch_rows():
                page = BeautifulSoup("".join(row.proto.body for row in ui.get("html")), "html.parser")
                return [[cell.get_text(strip=True) for cell in row.select("th, td")]
                        for row in page.select(".retrieval-batches tbody tr")]

            self.assertEqual(batch_rows(), [["第 1 批", "1–2", "第二轮补查遗漏的原文块 · 1 块待补查（第 2 次）"],
                                           ["第 2 批", "3–4", "已校验"], ["第 3 批", "5–6", "等待处理"]])

            document.update(active_batches=[dict(batch=1, stage="review_timeout_split", split_blocks=2, split_part=2)])
            projects_mod.save(path, state)
            ui.run()
            self.assertEqual(batch_rows()[0][2], "原文复查超时，分段补跑 · 2 个原文块，正在处理第 2 / 2 组")

            state["progress"].update(stage="finish", done=1)
            document.update(stage="done", completed_batches=3, verified_batches=[1, 2, 3], active_batches=[])
            projects_mod.save(path, state)
            ui.run()
            self.assertIn("正在验收相关信息并生成报告", [row.value for row in ui.info])
            self.assertEqual([row[2] for row in batch_rows()], ["已校验"] * 3)

            raw = r"PermissionError: [WinError 5] 拒绝访问。: 'C:\data\tmp' -> 'C:\data\state.json'"
            state.update(phase="blocked", retry="retrieve_queued", error=jobs_mod.UNEXPECTED_ERROR,
                         error_detail=raw, error_type="PermissionError")
            state["progress"].update(stage="scan", done=0)
            document.update(stage="batches", completed_batches=1, verified_batches=[2], failed_batches=[1])
            projects_mod.save(path, state)
            ui.run()
            self.assertFalse(ui.exception)
            notice = " ".join(row.value for row in ui.warning)
            self.assertIn("信息提取已暂停：任务意外中断", notice)
            self.assertIn("已校验的 1 / 3 批已保存，点击「开始提取」从中断处继续", notice)
            self.assertNotIn("PermissionError", notice)
            self.assertIn(raw, [row.value for row in ui.code])
            # A non-credential failure never offers to replace the key.
            self.assertNotIn("更新 DeepSeek API Key", [button.label for button in ui.button])
            self.assertIn("开始提取", [button.label for button in ui.button])
            self.assertNotIn("返回新建项目", [button.label for button in ui.button])
            self.assertEqual([row[2] for row in batch_rows()], ["提取未通过", "已校验", "待继续"])

    def test_intake_quota_pause_names_the_quota_and_leaves_batches_unjudged(self):
        from bs4 import BeautifulSoup
        from streamlit.testing.v1 import AppTest

        quota = "ChatGPT 订阅额度已用完。等待额度恢复后继续，或切换 AI 服务。"
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(chatgpt, "check_login"), \
                patch.object(chatgpt, "generate", side_effect=host.ModelQuotaError(quota)):
            st.cache_data.clear()
            folder = intake_fixture("额度用尽", [("report.txt", b"GDP grew 4% in 2025.")], False,
                                    provider="chatgpt")
            state = projects_mod.read_project(folder)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            for book in state["books"].values():
                book["confirmed"] = True
            state.update(phase="retrieve_queued", retrieve_run="a" * 32, frozen_books=state["books"],
                         feedback=[], correct=[])
            projects_mod.save(folder / "state.json", state)
            jobs_mod.work_once(folder, None, progress=jobs_mod.JobProgress())
            blocked = projects_mod.read_project(folder)
            self.assertEqual((blocked["phase"], blocked["error_type"]), ("blocked", "ModelQuotaError"))

            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=10)
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            notice = " ".join(row.value for row in ui.warning)
            self.assertIn("订阅额度已用完", notice)
            self.assertNotIn("提取结果需要核对", notice)
            self.assertIn("重新查询额度", notice)
            page = BeautifulSoup("".join(row.proto.body for row in ui.get("html")), "html.parser")
            steps = [row.select("th, td")[-1].get_text(strip=True)
                     for row in page.select(".retrieval-batches tbody tr")]
            self.assertEqual(steps, ["待继续"])

    def test_document_extraction_precedes_research_selection_and_synthesis(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(jobs_mod.BackgroundWorker, "submit") as submit:
            folder = intake_fixture("研究项目", [("report.txt", b"Annual report"),
                                ("notes.txt", b"Project notes")], False,
                                api_key="test-key", credential_secret=CREDENTIAL_SECRET)
            state_path = folder / "state.json"
            state = projects_mod.read_project(folder)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            state["books"]["sources/001.txt"]["fields"]["title"] = {
                "value": "Annual report", "status": "原件提取", "source": "正文",
            }
            projects_mod.save(state_path, state)
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "intake/"+folder.name
            ui.run()

            def button(label):
                return next(widget for widget in ui.button if widget.label == label)

            self.assertFalse(ui.exception)
            self.assertIn("#### 信息提取", [heading.value for heading in ui.markdown])
            files = ui.radio(key=f"bibliography-source-{folder.name}")
            self.assertFalse(files.proto.horizontal)
            self.assertEqual(files.options, ["report.txt :orange-badge[待确认]", "notes.txt :orange-badge[待确认]"])
            self.assertTrue(button("开始提取").proto.disabled)
            self.assertTrue(button("全部确认").proto.disabled)
            actions = ui.get_by_key("intake-review-actions")
            self.assertEqual([widget.label for widget in actions.button], ["全部确认", "开始提取"])
            self.assertEqual(button("开始提取").proto.type, "primary")
            self.assertEqual(button("确认并下一份").proto.type, "secondary")
            self.assertNotIn("确认并下一份", [widget.label for widget in actions.button])
            self.assertEqual([widget.value for widget in actions.caption],
                             ["待确认的资料需要逐份核对。", "还有 2 份待确认"])
            self.assertIn("还有 2 份待确认", [caption.value for caption in ui.caption])
            self.assertNotIn("待确认的资料信息", [expander.label for expander in ui.expander])
            self.assertNotIn("原文", [tab.label for tab in ui.tabs])
            self.assertTrue({"地域 / 对象", "期间", "研究维度", "纳入范围", "排除范围", "研究主题"}
                            .isdisjoint(field.label for field in ui.text_input))
            self.assertNotIn("我已核对所填地域和期间与研究主题一致", [field.label for field in ui.checkbox])
            self.assertNotIn("综合目标与用途", [field.label for field in ui.text_area])
            self.assertEqual(projects_mod.read_project(folder), state)
            submit.assert_not_called()

            button("确认并下一份").click().run()
            self.assertTrue(projects_mod.read_project(folder)["books"]["sources/001.txt"]["confirmed"])
            files = ui.radio(key=f"bibliography-source-{folder.name}")
            self.assertEqual(files.options, ["report.txt :green-badge[已确认]", "notes.txt :orange-badge[待确认]"])
            self.assertEqual(files.value, "sources/002.txt")
            self.assertIn("还有 1 份待确认", [caption.value for caption in ui.caption])
            button("确认并下一份").click().run()
            self.assertTrue(projects_mod.read_project(folder)["books"]["sources/002.txt"]["confirmed"])
            self.assertFalse(button("开始提取").proto.disabled)
            button("开始提取").click().run()
            self.assertFalse(ui.exception)
            queued = projects_mod.read_project(folder)
            self.assertEqual(queued["phase"], "retrieve_queued")
            self.assertNotIn("task", queued)
            self.assertNotIn("scope", queued)
            self.assertNotIn("extraction_mode", queued)
            submitted_folder, work = submit.call_args.args
            self.assertEqual(submitted_folder, folder)
            self.assertEqual((work.func, work.args), (jobs_mod.work_once, (folder, "test-key", queued["revision"])))
            retrieval_submissions = submit.call_count

            def model(system, payload, *, api_key, **settings):
                if "first" not in payload:
                    code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "客观状态")
                    return {"evidence": [dict(source_id=excerpt, claim="Annual report",
                                              subjects=["report"], why="Describes the report",
                                              details=[], relation_anchors=[], **{"class": code})
                                         for block, row in payload["target"].items()
                                         for excerpt, text in row["excerpts"].items() if text == "Annual report"],
                            "reasons": {block: "Reviewed" for block in payload["target"]}}
                return {"reviews": {block: dict(
                    reason="Checked against the source", edits=[]) for block in payload["target"]}}

            with patch.object(host, "model", side_effect=model):
                jobs_mod.work_once(folder, "test-key", queued["revision"])
            import streamlit
            with patch.object(streamlit, "download_button", wraps=streamlit.download_button) as download:
                ui.run()
                downloads = {call.args[0]: call for call in download.call_args_list}
                self.assertEqual(set(downloads), {"下载 Markdown", "下载 PDF"})
                md = downloads["下载 Markdown"]
                self.assertEqual(md.kwargs["mime"], "text/markdown")
                self.assertIn("Annual report", md.args[1]().decode("utf-8"))
                pdf = downloads["下载 PDF"]
                self.assertEqual(pdf.kwargs["mime"], "application/pdf")
                self.assertTrue(pdf.args[1]().startswith(b"%PDF"))
            setup = projects_mod.read_project(folder)
            self.assertEqual(setup["phase"], "evidence_review")
            self.assertFalse(ui.exception)
            self.assertTrue(any(w.label == "确认入库" for w in ui.button))
            self.assertEqual(ui.dataframe[0].value["信息"].tolist(), ["Annual report"])
            self.assertNotIn("task", setup)
            self.assertEqual(submit.call_count, retrieval_submissions)

    def test_workbench_and_project_steps_render(self):
        from streamlit.testing.v1 import AppTest
        from research_app import library_projects
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            from hashlib import sha256
            old = stage_fixture(Path(scratch) / sha256(b"local-dev").hexdigest() / ("a" * 32),
                                "历史项目", [("test.txt", b"Title")], False)
            before = (old / "state.json").read_bytes()
            pid = library_projects.create(Path(scratch)/"unified", "新研究", "研究问题")
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py")).run()
            self.assertFalse(ui.exception)
            self.assertIn("研究项目", [heading.value for heading in ui.header])
            self.assertEqual([b.label for b in ui.sidebar.button], ["研究项目", "共享资料库"])
            self.assertEqual([button.label for button in ui.button if button.proto.type == "primary"],
                             ["新建研究项目"])
            self.assertFalse(any(p.label=="历史项目（独立归档）" for p in ui.expander))
            ui.button(key="shared-open-"+pid).click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(ui.tabs)
            self.assertEqual([ui.button(key=f"project-step-button-{i}").label for i in range(1, 4)],
                             ["1 相关信息", "2 信息综合", "3 情报分析"])
            ui.button(key="project-step-button-2").click().run()
            self.assertIn("请先查找并确认相关信息。", [message.value for message in ui.info])
            ui.button(key="project-step-button-3").click().run()
            self.assertIn("请先查找并确认相关信息，无需先完成信息综合。", [message.value for message in ui.info])
            ui.button(key="nav-home").click().run()
            ui.button(key="nav-new").click().run()
            self.assertFalse(ui.file_uploader)
            self.assertEqual((old/"state.json").read_bytes(), before)

    def test_bulk_confirmation_only_accepts_automatically_confirmed_material(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            folder = intake_fixture("资料核对", [("first.txt", b"First report"), ("second.txt", b"Second report")], False)
            state = projects_mod.read_project(folder)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            first, second = state["books"]
            state["books"][first].update(confirmed=True, auto_confirmed=True)
            projects_mod.save(folder / "state.json", state)
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertIn("自动确认", ui.radio(key=f"bibliography-source-{folder.name}").options[0])
            next(b for b in ui.button if b.label == "全部确认").click().run()
            self.assertFalse(ui.exception)
            saved = projects_mod.read_project(folder)["books"]
            self.assertTrue(saved[first]["confirmed"])
            self.assertFalse(saved[first]["auto_confirmed"])
            self.assertEqual(saved[second], state["books"][second])
            self.assertTrue(next(b for b in ui.button if b.label == "开始提取").disabled)

    def test_web_snapshot_review_shows_capture_preview_with_truncation_notice(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = intake_fixture("网页核对", [("report.txt", b"Example report")], False)
            state_path = folder / "state.json"
            state = projects_mod.read(state_path)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            old, new = "sources/001.txt", "sources/001.json"
            (folder / old).rename(folder / new)
            state["sources"][0]["source"] = new
            state["books"] = {new: dict(state["books"].pop(old), source_type="webpage", preview_truncated=True,
                preview=[dict(location="web/00001/heading", text="抓取标题 <b>&amp;</b>"),
                         dict(location="web/00002/paragraph", text="正文第一段 \"引号\"")])}
            projects_mod.save(state_path, state)

            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertIn("原文", [panel.label for panel in ui.expander])
            shown = "\n".join(text.value for text in ui.text)
            self.assertIn("抓取标题 <b>&amp;</b>", shown)
            self.assertIn("正文第一段 \"引号\"", shown)
            self.assertTrue(any("仅显示抓取正文的开头部分" in caption.value for caption in ui.caption))

    def test_source_type_tabs_save_citation_fields_without_online_candidates(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = intake_fixture("书目核对", [("report.txt", b"Example report")], False)
            state_path = folder / "state.json"
            state = projects_mod.read(state_path)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            source = "sources/001.txt"
            state["books"][source]["note"] = host.lookup({})[1]
            projects_mod.save(state_path, state)

            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "intake/"+folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertIn("原文", [panel.label for panel in ui.expander])
            self.assertNotIn("原文位置", [select.label for select in ui.selectbox])
            self.assertFalse(any("DOI" in caption.value for caption in ui.caption))
            self.assertNotIn("联网候选", [select.label for select in ui.selectbox])
            self.assertFalse(ui.warning)

            source_types = ("图书", "期刊", "报告", "图书章节", "网页", "其他")
            selector = next(widget for widget in ui.selectbox if widget.label == "资料类型")
            self.assertEqual(selector.options, list(source_types))
            selector.set_value("book").run()
            self.assertIn("ISBN", [field.label for field in ui.text_input])
            self.assertNotIn("卷", [field.label for field in ui.text_input])
            next(widget for widget in ui.selectbox if widget.label == "资料类型").set_value("journal_article").run()
            journal = ui
            more = next(panel for panel in journal.expander if panel.label == "更多字段")
            self.assertNotIn("文章标题", [field.label for field in more.text_input])
            self.assertTrue({"刊名", "卷", "DOI"}.issubset(field.label for field in more.text_input))
            for label, value in (("文章标题", "Example report"), ("刊名", "Example Journal"), ("卷", "12")):
                next(field for field in journal.text_input if field.label == label).set_value(value)
            more = next(panel for panel in journal.expander if panel.label == "更多字段")
            next(field for field in more.text_input if field.label == "DOI").set_value("10.1234/example")
            next(button for button in journal.button if button.label == "确认并下一份").click().run()
            self.assertFalse(ui.exception)
            saved = projects_mod.read(state_path)["books"][source]
            self.assertTrue(saved["confirmed"])
            self.assertEqual(saved["source_type"], "journal_article")
            self.assertEqual(saved["fields"]["doi"]["value"], "10.1234/example")
            reference, = references_mod.reference_rows({"units": [{"evidence_ids": ["evidence"]}]},
                                           {"evidence": {"source": source, "id": "evidence"}}, {source: saved})
            self.assertEqual(reference["type"], "journal_article")
            self.assertEqual(reference["container"], "Example Journal")
            self.assertEqual(reference["volume"], "12")
            self.assertEqual(reference["url"], "https://doi.org/10.1234/example")

    @staticmethod
    def image_document():
        from zipfile import ZipFile

        from PIL import Image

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
            other = io.BytesIO()
            Image.new("RGB", (2, 2), "black").save(other, format="PNG")
            archive.writestr("word/media/second.png", other.getvalue())

        return raw_document.getvalue()

    def test_deepseek_manual_image_review_saves_text_and_skips_blank(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = intake_fixture("图片核对", [("report.docx", self.image_document())], False)
            state_path = folder / "state.json"
            state = projects_mod.read(state_path)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            projects_mod.save(state_path, state)

            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "intake/"+folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue({"原件位置", "查看原文", "技术详情"}.isdisjoint(panel.label for panel in ui.expander))
            self.assertNotIn("核对说明", [field.label for field in ui.text_input])

            ui.text_area[0].set_value("Industry | GDP growth\nRetail | 6%")
            next(button for button in ui.button if button.label == "保存图片核对结果").click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(ui.warning)
            saved = projects_mod.read(state_path)["adapters"]["sources/001.docx"]["images"]
            self.assertEqual([entry["status"] for entry in saved], ["transcribed", "no_research_text"])
            self.assertEqual(saved[0]["text"], "Industry | GDP growth\nRetail | 6%")
            self.assertNotIn("text", saved[1])
            self.assertIn("图片已全部核对", [caption.value for caption in ui.caption])
            self.assertEqual([tab.label for tab in ui.tabs if tab.label.startswith("图片")],
                             ["图片 1 · 已核对", "图片 2 · 已核对"])
            # Wide and stacked chart review both keep the bibliography and confirmation controls.
            self.assertTrue(ui.text_input)
            self.assertEqual(ui.button(key="image-review-wide-switch").label, "退出宽屏核对")
            self.assertIn("确认并下一份", [button.label for button in ui.button])
            ui.button(key="image-review-wide-switch").click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(ui.text_input)
            self.assertEqual(ui.button(key="image-review-wide-switch").label, "宽屏核对")
            self.assertTrue(ui.text_area)
            ui.button(key="image-review-wide-switch").click().run()
            self.assertTrue(ui.text_input)
            self.assertIn("确认并下一份", [button.label for button in ui.button])

    def test_blocked_batch_renders_image_review_for_each_pending_docx(self):
        from zipfile import ZipFile
        from streamlit.testing.v1 import AppTest

        first = self.image_document()
        second = io.BytesIO()
        with ZipFile(io.BytesIO(first)) as source, ZipFile(second, "w") as target:
            for item in source.infolist():
                data = source.read(item)
                target.writestr(item, data.replace(b"Example report", b"Second report")
                                if item.filename == "word/document.xml" else data)
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            # File names that normalize alike must still get distinct image-review containers.
            folder = intake_fixture("图片核对", [("a b.docx", first), ("a-b.docx", second.getvalue())], False)
            state_path = folder / "state.json"
            state = projects_mod.read(state_path)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            # Give the sources keys that a lossy key normalization would merge.
            encoded = json.dumps(state, ensure_ascii=False)
            for index, name in ((1, "a b"), (2, "a-b")):
                (folder / f"sources/{index:03}.docx").rename(folder / f"sources/{name}.docx")
                encoded = encoded.replace(f"sources/{index:03}.docx", f"sources/{name}.docx")
            state = json.loads(encoded)
            state.update(phase="blocked", retry="retrieve_queued", error="提取暂停")
            projects_mod.save(state_path, state)
            self.assertEqual(sorted(intake_mod.extraction_readiness(state)[1]), ["sources/a b.docx", "sources/a-b.docx"])

            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            forms = [button for button in ui.button if button.label == "保存图片核对结果"]
            self.assertEqual(len(forms), 2)

    def test_blocked_chatgpt_intake_batch_keeps_login_entry_when_login_expired(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(chatgpt, "check_login", side_effect=ValueError("请在浏览器完成登录。")):
            st.cache_data.clear()
            folder = intake_fixture("登录失效", [("report.txt", b"Test report")], False, provider="chatgpt")
            state = projects_mod.read_project(folder)
            state.update(phase="blocked", retry="bibliography_queued", error="ChatGPT 登录已失效，请重新登录")
            projects_mod.save(folder / "state.json", state)
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=10)
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(ui.button(key="chatgpt-login-retry-" + folder.name))
            self.assertTrue(ui.button(key="chatgpt-check-retry-" + folder.name))
            # The pause notice is the one yellow box; the login entry sits right under it, above the primary button.
            self.assertEqual([row.value for row in ui.warning if "登录" in row.value],
                             ["资料初始化遇到问题：ChatGPT 登录已失效，请重新登录。点击「重试资料解析」重新识别。"])
            labels = [button.label for button in ui.button]
            self.assertLess(labels.index("打开 ChatGPT 登录"), labels.index("重试资料解析"))

    def test_deepseek_start_extraction_skips_untranscribed_images(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(jobs_mod.BackgroundWorker, "submit") as submit:
            folder = intake_fixture("默认跳过图片", [("report.docx", self.image_document())],
                                False, api_key="test-key", credential_secret=CREDENTIAL_SECRET)
            state = projects_mod.read_project(folder)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            source = state["sources"][0]["source"]
            state["books"][source]["confirmed"] = True
            projects_mod.save(folder / "state.json", state)
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=10)
            ui.session_state["route"] = "intake/"+folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(any("开始提取时默认跳过" in item.value for item in ui.caption))
            next(button for button in ui.button if button.label == "开始提取").click().run()
            self.assertFalse(ui.exception)
            saved = projects_mod.read_project(folder)
            self.assertEqual(saved["phase"], "retrieve_queued")
            adapter = saved["adapters"][source]
            self.assertEqual([entry["status"] for entry in adapter["images"]], ["no_research_text"] * 2)
            self.assertTrue(all("DeepSeek 未识别" in entry["review_note"] for entry in adapter["images"]))
            self.assertEqual(intake_mod.extraction_readiness(saved), ([], {}))
            submit.assert_called()

    def test_chatgpt_image_is_attached_to_cli_and_parsed_as_text(self):
        raw, *_ = (image for _, image in ingest.images(self.image_document()))
        expected = "| 指标 | 2026e |\n| GDP | -1.6 |"
        events = [
            {"type": "item.completed", "item": {"type": "agent_message",
                                               "text": json.dumps({"text": expected})}},
            {"type": "turn.completed"},
        ]

        requests = []

        def run(args, **options):
            requests.append((args[args.index("--model") + 1],
                             next(arg for arg in args if arg.startswith("model_reasoning_effort="))))
            attachment = Path(options["cwd"]) / args[args.index("--image") + 1]
            self.assertTrue(attachment.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertIn("original language", options["input"])
            self.assertIn("every table and statistical chart as a Markdown table", options["input"])
            output = events
            if len(requests) == 2:
                message = dict(events[0]["item"], text=f'```json\n{events[0]["item"]["text"]}\n```')
                output = [dict(events[0], item=message), events[1]]
            return Mock(returncode=0, stdout="\n".join(map(json.dumps, output)))

        with patch.object(chatgpt, "codex_process", return_value=("codex", {})), patch.object(
            chatgpt.subprocess, "run", side_effect=run
        ):
            self.assertEqual(chatgpt.transcribe_image(raw), expected)
            self.assertEqual(chatgpt.transcribe_image(raw, model_name="gpt-6.1-terra",
                                                         reasoning_effort="high"), expected)
        self.assertEqual(requests, [("gpt-6.1-terra", 'model_reasoning_effort="medium"'),
                                    ("gpt-6.1-terra", 'model_reasoning_effort="high"')])

    def test_chatgpt_image_drafts_are_prefilled_and_editable_before_saving(self):
        import streamlit
        from streamlit.testing.v1 import AppTest

        first = "单位：%\n\n| 指标 | 2026e |\n| :--- | ---: |\n| 实际 GDP \\| 增速 | -1.6 |\n\n说明：初值"
        second = "原表单位：百分比"
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = intake_fixture("图片识别", [("report.docx", self.image_document())],
                                False, provider="chatgpt")
            with patch.object(chatgpt, "generate", return_value={"fields": {}}), patch.object(chatgpt, "check_login") as login, patch.object(
                chatgpt, "transcribe_image", side_effect=lambda raw, **_: {common.digest(image): text for (_, image), text in zip(ingest.images(self.image_document()), (first, second), strict=True)}[common.digest(raw)]
            ) as transcribe:
                jobs_mod.work_once(folder, None)
                self.assertEqual(transcribe.call_count, 2)
                login.assert_called_once()
            state_path = folder / "state.json"
            state = projects_mod.read(state_path)
            self.assertEqual(state["phase"], "bibliography_review")
            self.assertEqual(state["adapters"], {})
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=12)
            ui.session_state["route"] = "intake/"+folder.name
            ui.run()
            self.assertFalse(ui.exception)
            warnings = [warning.value for warning in ui.warning]
            self.assertTrue(any("2 张图片的转录草稿已生成，等待核对" in warning for warning in warnings))
            self.assertFalse(any("unresolved visual:" in warning for warning in warnings))
            self.assertEqual(len(ui.dataframe), 1)
            self.assertEqual(ui.dataframe[0].value.iloc[0].tolist(), ["实际 GDP | 增速", "-1.6"])
            self.assertEqual([field.value for field in ui.text_area if field.label != "粘贴的表格内容"],
                             ["单位：%", "说明：初值", second])
            self.assertNotIn("用 GPT 识别图片", [button.label for button in ui.button])
            self.assertNotIn("GPT 转录草稿。请对照原图核对后保存。", [caption.value for caption in ui.caption])
            image_tabs = [tab for tab in ui.tabs if tab.label in {"图片 1 · 待核对", "图片 2 · 待核对"}]
            self.assertEqual([len(tab.divider) for tab in image_tabs], [0, 0])
            self.assertEqual([checkbox.label for tab in image_tabs for checkbox in tab.checkbox], ["该图无需录入"] * 2)
            self.assertEqual(projects_mod.read(state_path)["adapters"], {})

            def edit_cell(frame, **options):
                updated = frame.copy()
                updated.iloc[0, 1] = "-1.8"
                return updated

            header = next(field for field in ui.text_input if field.label == "第 2 列表头")
            header.set_value("2026 估计值")
            with patch.object(streamlit, "data_editor", side_effect=edit_cell):
                next(button for button in ui.button if button.label == "保存图片核对结果").click().run()
            edited = first.replace("-1.6", "-1.8").replace("2026e", "2026 估计值")
            self.assertFalse(ui.exception)
            images = projects_mod.read(state_path)["adapters"]["sources/001.docx"]["images"]
            self.assertEqual([image["text"] for image in images], [edited, second])
            self.assertFalse(any("等待核对" in warning.value for warning in ui.warning))

    def test_image_without_text_is_preselected_but_needs_a_saved_confirmation(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = intake_fixture("装饰图", [("report.docx", self.image_document())], False, provider="chatgpt")
            with patch.object(chatgpt, "generate", return_value={"fields": {}}), patch.object(chatgpt, "check_login"), \
                    patch.object(chatgpt, "transcribe_image", return_value=""):
                jobs_mod.work_once(folder, None)
            state_path = folder / "state.json"
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=12)
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            boxes = [box for box in ui.checkbox if box.label == "该图无需录入"]
            self.assertEqual([box.value for box in boxes], [True, True])
            self.assertEqual(sum("AI 未识别出可转录文字" in caption.value for caption in ui.caption), 2)
            self.assertTrue(any("其中 2 张 AI 未识别出文字" in warning.value for warning in ui.warning))
            self.assertEqual(projects_mod.read(state_path)["adapters"], {})
            next(button for button in ui.button if button.label == "保存图片核对结果").click().run()
            images = projects_mod.read(state_path)["adapters"]["sources/001.docx"]["images"]
            self.assertEqual([image["status"] for image in images], ["no_research_text"] * 2)

    def test_unreviewed_images_are_reported_and_block_extraction_until_saved(self):
        import streamlit
        from streamlit.testing.v1 import AppTest

        drafts = ("| 指标 | 2026e |\n| --- | --- |\n| GDP | -1.6 |\n\n资料来源：示例", "")
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = intake_fixture("待核对", [("report.docx", self.image_document())], False, provider="chatgpt")
            by_image = {common.digest(image): text for (_, image), text
                        in zip(ingest.images(self.image_document()), drafts, strict=True)}
            with patch.object(chatgpt, "generate", return_value={"fields": {}}), patch.object(chatgpt, "check_login"), \
                    patch.object(chatgpt, "transcribe_image", side_effect=lambda raw, **_: by_image[common.digest(raw)]):
                jobs_mod.work_once(folder, None)
            state_path = folder / "state.json"
            state = projects_mod.read(state_path)
            for book in state["books"].values():
                book.update(confirmed=True, source_type="report")
            projects_mod.save(state_path, state)
            self.enterContext(patch.object(chatgpt, "check_login"))
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=12)
            ui.session_state["route"] = "intake/" + folder.name
            button = lambda label: next(item for item in ui.button if item.label == label)
            files = lambda: ui.radio(key=f"bibliography-source-{folder.name}").options
            captions = lambda: [caption.value for caption in ui.caption]

            with patch.object(streamlit, "data_editor", wraps=streamlit.data_editor) as editor:
                ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual(editor.call_args.kwargs["height"], "content")
            self.assertEqual(files(), ["report.docx :orange-badge[图片待核对 2]"])
            self.assertTrue(button("开始提取").proto.disabled)
            self.assertIn("还有 2 张图片待核对", captions())
            self.assertNotIn("资料信息已全部确认。", captions())
            self.assertIn("一次保存全部 2 张图片。图片 2 未识别出文字，已预选「该图无需录入」，不改动就按无需录入保存。",
                          captions())
            self.assertEqual(button("保存图片核对结果").proto.type, "primary")
            self.assertIn("表格下方文字", [field.label for field in ui.text_area])
            self.assertNotIn("说明文字", [field.label for field in ui.text_area])

            button("保存图片核对结果").click().run()
            self.assertFalse(ui.exception)
            self.assertEqual(files(), ["report.docx :green-badge[已确认]"])
            self.assertFalse(button("开始提取").proto.disabled)
            self.assertIn("资料信息已全部确认。", captions())
            self.assertEqual(button("保存图片核对结果").proto.type, "secondary")

    def test_text_typed_under_a_preselected_skip_is_not_silently_dropped(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = intake_fixture("待核对", [("report.docx", self.image_document())], False, provider="chatgpt")
            with patch.object(chatgpt, "generate", return_value={"fields": {}}), patch.object(chatgpt, "check_login"), \
                    patch.object(chatgpt, "transcribe_image", return_value=""):
                jobs_mod.work_once(folder, None)
            self.enterContext(patch.object(chatgpt, "check_login"))
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=12)
            ui.session_state["route"] = "intake/" + folder.name
            save = lambda: next(item for item in ui.button if item.label == "保存图片核对结果").click().run()
            stored = lambda: projects_mod.read(folder / "state.json")["adapters"]
            ui.run()

            # Image 1 is typed into; image 2 gets a whole pasted table.
            next(item for item in ui.text_area if item.label.startswith("转录")).set_value("石油产量增长 5%")
            [item for item in ui.text_area if item.label == "粘贴的表格内容"][1].set_value("指标\t2026e\nGDP\t-1.8")
            [item for item in ui.button if item.label == "预览粘贴表格"][1].click().run()
            next(item for item in ui.button if item.label == "确认写入转录").click().run()
            save()
            self.assertFalse(ui.exception)
            self.assertEqual(stored(), {})
            self.assertEqual([error.value for error in ui.error], [
                f"图片 {number} 的转录有误，未保存：已录入内容，但「该图无需录入」仍勾选着。"
                "要保存录入内容请取消勾选；确实无需录入请清空内容。" for number in (1, 2)])

            for box in [item for item in ui.checkbox if item.label == "该图无需录入"]:
                box.uncheck()
            save()
            self.assertFalse(ui.exception)
            saved = stored()["sources/001.docx"]["images"]
            self.assertEqual([(image["status"], image["text"]) for image in saved], [
                ("transcribed", "石油产量增长 5%"),
                ("transcribed", "| 指标 | 2026e |\n| --- | --- |\n| GDP | -1.8 |")])

    def test_unparsed_content_continues_only_after_an_explicit_confirmation(self):
        from streamlit.testing.v1 import AppTest
        from test_extraction_quality import unparsed_layout_document
        from research_app.stages.extraction import batches as batches_mod
        from research_core import ingest

        page = "<html><body><h1>报告</h1><p>石油产量增加。</p><img src='chart.png'></body></html>".encode()
        layout = unparsed_layout_document()
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = intake_fixture("版式资料", [("layout.docx", layout), ("page.html", page)], False, provider="chatgpt")
            state_path = folder / "state.json"
            state = projects_mod.read(state_path)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            for book in state["books"].values():
                book.update(confirmed=True, source_type="report")
            state.update(phase="retrieve_queued", retrieve_run="first")
            projects_mod.save(state_path, state)
            with self.assertRaisesRegex(ValueError, "尚未完整解析") as blocked:
                batches_mod.retrieve_job(folder, state, Mock())
            jobs_mod.block_job(state, "retrieve_queued", blocked.exception, None)
            projects_mod.save(state_path, state)

            self.enterContext(patch.object(chatgpt, "check_login"))
            self.enterContext(patch.object(jobs_mod, "work_once"))
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=12)
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            warnings = "\n".join(warning.value for warning in ui.warning)
            self.assertIn("合并单元格（行列对应可能错位）", warnings)
            self.assertIn("未扫描的图片文件（不进入图片核对）：word/media/background.png", warnings)
            self.assertIn("HTML 包含需要人工核对的媒体内容", warnings)
            confirm = next(button for button in ui.button if button.label == "确认并继续提取")
            self.assertTrue(confirm.disabled)
            self.assertEqual(projects_mod.read(state_path)["adapters"], {})
            next(box for box in ui.checkbox if box.label.startswith("我已核对上述未解析内容")).check().run()
            next(button for button in ui.button if button.label == "确认并继续提取").click().run()
            self.assertFalse(ui.exception)
            saved = projects_mod.read(state_path)
            self.assertEqual(saved["phase"], "retrieve_queued")
            self.assertNotEqual(saved["retrieve_run"], "first")
            for row in saved["sources"]:
                adapter = saved["adapters"][row["source"]]
                self.assertEqual(adapter["source_hash"], row["hash"])
                record = ingest.parse_document((folder / row["source"]).read_bytes(), row["source"], adapter)
                self.assertEqual(record["parse_status"], "parsed", record["issues"])

    def test_transcription_problems_flag_misplaced_table_paste(self):
        from research_app import transcription

        clean = ("单位：%\n\n| 行业 | 实际增速 | GDP占比 |\n| --- | --- | --- |\n| GDP总量 | -2.3% | 100% |\n\n"
                 "说明：初值\nIndustry | GDP growth")
        self.assertEqual(transcription.problems(clean), [])
        # N1: the whole table landed in the last header input (the browser drops the newlines, keeps tabs).
        pasted = "GDP占比GDP总量\t-2.3%\t0.2%\t4730\t100% 批发与零售业\t-6.0%"
        header_paste = f"| 行业 | 实际增速 | {pasted} |\n| --- | --- | --- |\n| GDP总量 | -2.3% | 100% |"
        issue, = transcription.problems(header_paste)
        self.assertIn("第 3 列表头含多列内容", issue)
        # A two-line header cell is legitimate: Table.markdown itself writes in-cell line breaks as <br>.
        self.assertEqual(transcription.problems(
            "| 年份 | 2023年<br>（亿元） |\n| --- | --- |\n| GDP | 1 |"), [])
        self.assertIn("第 1 行有单元格含多列内容", transcription.problems(
            "| 行业 | 增速 |\n| --- | --- |\n| GDP\t1% | 1% |")[0])
        self.assertIn("未并入表格", transcription.problems(
            "| 行业 | 增速 |\n| --- | --- |\n| GDP | 1% |\n| 零售 | 2% | 3% |")[0])
        self.assertIn("粘贴整张表格", transcription.problems("行业\t增速\nGDP\t1%")[0])

    def test_parse_paste_reads_tab_and_markdown_tables_and_rejects_ragged_rows(self):
        from research_app import transcription

        table = transcription.parse_paste("行业\t实际增速\t名义增速\r\nGDP总量\t-2.3%\t0.2%\n\n零售\t\t2.0%\n")
        self.assertEqual(table.header, ("行业", "实际增速", "名义增速"))
        self.assertEqual(table.rows, (("GDP总量", "-2.3%", "0.2%"), ("零售", "", "2.0%")))
        self.assertEqual(transcription.problems(table.markdown(table.header, table.rows)), [])
        markdown = "| 指标 | 2026e |\n| --- | --- |\n| GDP | -1.6 |"
        parsed = transcription.parse_paste(markdown)
        self.assertEqual(parsed.markdown(parsed.header, parsed.rows), markdown)
        for text, message in (("行业\t增速\nGDP\t1%\t2%\n零售\t3%", "第 2 行的列数与表头（2 列）不符"),
                              ("只有一列\n数据", "未识别到多列"),
                              ("行业\t增速", "没有数据行"),
                              ("| 指标 | 2026e |\n| GDP | -1.6 |", "未识别到 Markdown 表格"),
                              (markdown + "\n| GDP | -1.6 | 3 |", "列数与表头（2 列）不符"),
                              ("  \n", "粘贴内容为空")):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, message):
                transcription.parse_paste(text)

    def test_mutate_refuses_transcription_with_table_in_header(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            original = self.image_document()
            folder = staged_project("alice", "图表核对", [("report.docx", original)], False)
            state = projects_mod.read_project(folder)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            projects_mod.save(folder / "state.json", state)
            source = state["sources"][0]["source"]
            texts = ["| 指标 | 2026e\tGDP\t-1.6 |\n| --- | --- |\n| GDP | -1.6 |", "经核对的转录"]
            images = [dict(location=meta["location"], media_hash=meta["media_hash"], status="transcribed",
                           method="visual_transcription", review_note="已核对原图", text=text)
                      for (meta, _), text in zip(ingest.images(original), texts, strict=True)]
            adapter = {"source_hash": state["sources"][0]["hash"], "images": images}
            with self.assertRaisesRegex(ValueError, "图片 1 的转录有误，不能保存为已核对：表格 1 第 2 列表头"):
                jobs_mod.mutate(folder, state["revision"], state["phase"], adapters={source: adapter})
            self.assertEqual(projects_mod.read_project(folder)["adapters"], {})

    def chatgpt_draft_review(self, scratch, first):
        from streamlit.testing.v1 import AppTest

        folder = intake_fixture("图片识别", [("report.docx", self.image_document())], False, provider="chatgpt")
        drafts = dict(zip((common.digest(image) for _, image in ingest.images(self.image_document())),
                          (first, "原表单位：百分比")))
        with patch.object(chatgpt, "generate", return_value={"fields": {}}), patch.object(
                chatgpt, "check_login"), patch.object(
                chatgpt, "transcribe_image", side_effect=lambda raw, **_: drafts[common.digest(raw)]):
            jobs_mod.work_once(folder, None)
        ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=12)
        ui.session_state["route"] = "intake/" + folder.name
        ui.run()
        self.assertFalse(ui.exception)
        return folder, ui

    def test_table_pasted_into_header_blocks_saving_as_reviewed(self):
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder, ui = self.chatgpt_draft_review(scratch, "| 指标 | 2026e |\n| --- | --- |\n| GDP | -1.6 |")
            header = next(field for field in ui.text_input if field.label == "第 2 列表头")
            header.set_value("2026eGDP\t-1.6\t零售\t2.0")
            next(button for button in ui.button if button.label == "保存图片核对结果").click().run()
            self.assertFalse(ui.exception)
            error, = [item.value for item in ui.error]
            self.assertIn("图片 1 的转录有误，未保存：表格 1 第 2 列表头含多列内容", error)
            self.assertEqual(projects_mod.read_project(folder)["adapters"], {})
            self.assertNotIn("图片已全部核对", [caption.value for caption in ui.caption])

    def test_pasted_table_is_previewed_then_written_into_the_transcription(self):
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            first = "单位：%\n\n| 指标 | 2026e |\n| --- | --- |\n| GDP | -1.6 |\n\n说明：初值"
            folder, ui = self.chatgpt_draft_review(scratch, first)
            paste = next(field for field in ui.text_area if field.label == "粘贴的表格内容")
            paste.set_value("指标\t2026e\t2027f\nGDP\t-1.8\t5.0\n非石油\t4.5\t4.8")
            def keyed(node):
                found = [node.key] if str(getattr(node, "key", None) or "").startswith(("image-tabs-", "paste-panel-")) else []
                children = getattr(node, "children", {})
                return found + [key for child in (children.values() if isinstance(children, dict) else children)
                                for key in keyed(child)]

            stable = keyed(ui._tree)
            next(button for button in ui.button if button.label == "预览粘贴表格").click().run()
            self.assertFalse(ui.exception)
            # The image tabs and paste panels keep their identity across the preview rerun, so the browser
            # neither jumps back to 图片 1 nor collapses the panel that shows the preview.
            self.assertEqual([key.split("-")[0] for key in stable], ["image", "paste", "paste"])
            self.assertEqual(keyed(ui._tree), stable)
            self.assertIn("解析为 3 列 × 2 行数据。表头：指标 / 2026e / 2027f", [item.value for item in ui.caption])
            self.assertEqual(ui.dataframe[1].value.values.tolist(), [["GDP", "-1.8", "5.0"], ["非石油", "4.5", "4.8"]])
            self.assertTrue(any("行列数与原表不符：原表 2 列 × 1 行，粘贴的表 3 列 × 2 行" in item.value
                                for item in ui.warning))
            self.assertEqual(projects_mod.read_project(folder)["adapters"], {})

            next(button for button in ui.button if button.label == "确认写入转录").click().run()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.dataframe[0].value.values.tolist(), [["GDP", "-1.8", "5.0"], ["非石油", "4.5", "4.8"]])
            self.assertEqual([field.value for field in ui.text_area if field.label == "粘贴的表格内容"], ["", ""])
            next(button for button in ui.button if button.label == "保存图片核对结果").click().run()
            self.assertFalse(ui.exception)
            saved = projects_mod.read_project(folder)["adapters"]["sources/001.docx"]["images"]
            self.assertEqual(saved[0]["text"], "单位：%\n\n| 指标 | 2026e | 2027f |\n| --- | --- | --- |\n"
                                               "| GDP | -1.8 | 5.0 |\n| 非石油 | 4.5 | 4.8 |\n\n说明：初值")
            self.assertIn("图片已全部核对", [caption.value for caption in ui.caption])

    def test_paste_changed_after_preview_is_not_written(self):
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder, ui = self.chatgpt_draft_review(scratch, "| 指标 | 2026e |\n| --- | --- |\n| GDP | -1.6 |")
            next(field for field in ui.text_area if field.label == "粘贴的表格内容").set_value("指标\t2026e\nGDP\t-1.8")
            next(button for button in ui.button if button.label == "预览粘贴表格").click().run()
            next(field for field in ui.text_area if field.label == "粘贴的表格内容").set_value("指标\t2026e\nGDP\t-9.9")
            next(button for button in ui.button if button.label == "确认写入转录").click().run()
            self.assertFalse(ui.exception)
            self.assertIn("粘贴内容在预览后有改动，请先重新预览。", [item.value for item in ui.warning])
            self.assertEqual(ui.dataframe[0].value.values.tolist(), [["GDP", "-1.6"]])

    def test_duplicate_upload_rejected_without_creating_batch(self):
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            original = self.image_document()
            with self.assertRaisesRegex(ValueError, "内容完全相同"):
                staged_project("alice", "重复资料", [("report.docx", original), ("copy.docx", original)], False)
            self.assertFalse(list((projects_mod.data_root() / "test-workspaces").rglob("state.json")))

    def test_confirmed_visual_adapter_defers_parser_cache_until_retrieval(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            original = self.image_document()
            folder = staged_project("alice", "图表核对", [("report.docx", original)], False)
            state = projects_mod.read_project(folder)
            intake_mod.bibliography(folder, state, lambda *_: {"fields": {}})
            projects_mod.save(folder / "state.json", state)
            source = state["sources"][0]["source"]
            images = [dict(location=meta["location"], media_hash=meta["media_hash"],
                           status="transcribed", method="visual_transcription",
                           review_note="已核对原图", text="经核对的转录") for meta, _ in ingest.images(original)]
            adapter = {"source_hash": state["sources"][0]["hash"], "images": images}
            with patch.object(ingest, "parse_document", side_effect=AssertionError("Premature formal parse")), patch.object(
                ingest, "images", side_effect=AssertionError("Repeated image scan")
            ):
                jobs_mod.mutate(folder, state["revision"], state["phase"], adapters={source: adapter})
            self.assertFalse((folder / "library" / "parsed").exists())
            adapter_path = folder / "adapters.json"
            projects_mod.save(adapter_path, {source: adapter})
            self.assertEqual(retrieve.plan(folder, "first-parse", adapter_path=adapter_path)["metrics"]["parsed"], 1)
            with patch.object(ingest, "parse_document", side_effect=AssertionError("Unexpected reparse")):
                self.assertEqual(intake_mod.parsed_upload(folder, source, adapter)["parse_status"], "parsed")
                self.assertEqual(retrieve.plan(folder, "cached-adapter", adapter_path=adapter_path)["metrics"]["parse_reused"], 1)

    def test_cloud_access_without_login_or_secrets(self):
        import streamlit
        from streamlit.testing.v1 import AppTest
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "0"}), patch.object(streamlit,"secrets",{}):
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py")).run()
            self.assertFalse(ui.exception)
            self.assertFalse(ui.error)
            self.assertTrue(any(b.key == "nav-new" for b in ui.button))
            self.addCleanup(ui.session_state["temporary-workspace"].close)
            self.assertFalse((Path(scratch)/"unified"/"research.db").exists())

    def test_new_project_requires_an_ai_key_before_initialization(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(host, "model", return_value={"fields": {}}), patch.object(host, "lookup", return_value=([], "")):
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            ui.button(key="nav-shared-intake").click().run()
            self.assertEqual({w.label for w in ui.checkbox}, {"确认仅发送上述公开搜索词", "确认获取该公开网页"})
            self.assertFalse(any(w.value for w in ui.checkbox))
            ui.selectbox(key="new-ai-provider").set_value("deepseek").run()
            ui.file_uploader[0].upload("example.txt", b"Test report", "text/plain")
            next(button for button in ui.button if button.label == "开始处理").click().run()
            self.assertEqual(ui.error[0].value, "请填写 DeepSeek API Key。")
            self.assertFalse(intake_paths())

            next(field for field in ui.text_input if field.label == "DeepSeek API Key").set_value("test-key")
            next(button for button in ui.button if button.label == "开始处理").click().run()
            self.assertFalse(ui.exception)
            state_path, = intake_paths()
            self.assertEqual("intake/"+state_path.parent.name, ui.session_state["route"])
            state = projects_mod.read(state_path)
            self.assertEqual(state["phase"], "bibliography_review")
            self.assertTrue(state["online"])

    def test_initialization_rolls_back_partial_results_and_storage_failure(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}), patch.object(
            host, "lookup", return_value=([], "")
        ), patch.object(host, "model", side_effect=[{"fields": {}}, ValueError("second source failed")]):
            args = dict(provider="deepseek", api_key="test-key", credential_secret="test-secret")
            with self.assertRaisesRegex(ValueError, "second source failed"):
                jobs_mod.initialize_workspace(Path(scratch) / "intake", "Example", [("one.txt", b"One"), ("two.txt", b"Two")], **args)
            self.assertFalse(list((Path(scratch) / "intake").iterdir()))
            with patch.object(projects_mod, "save_project_key", side_effect=OSError("disk failure")):
                with self.assertRaises(OSError):
                    jobs_mod.initialize_workspace(Path(scratch) / "intake", "Example", [("one.txt", b"One")], **args)
            self.assertFalse(list((Path(scratch) / "intake").iterdir()))

    def test_hosted_encrypted_keys_are_bound_to_a_project(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            secret = "synthetic-test-deployment-secret"
            first = staged_project("alice", "First", [("first.txt", b"First report")], False,
                               api_key="first-key", credential_secret=secret)
            second = staged_project("bob", "Second", [("second.txt", b"Second report")], False)
            protected = (first / ".deepseek-key").read_bytes()
            (second / ".deepseek-key").write_bytes(protected)
            self.assertEqual(projects_mod.read_project_key(first, secret), "first-key")
            self.assertIsNone(projects_mod.read_project_key(first, "changed-deployment-secret"))
            self.assertIsNone(projects_mod.read_project_key(second, secret))


    def test_new_project_accepts_directory_upload(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(host, "model", return_value={"fields": {}}), patch.object(host, "lookup", return_value=([], "")):
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-shared-library").click().run()
            ui.button(key="nav-shared-intake").click().run()
            ui.selectbox(key="new-ai-provider").set_value("deepseek").run()
            ui.segmented_control(key="project-upload-mode").set_value("选择文件夹").run()
            uploader = ui.file_uploader[0]
            self.assertEqual(uploader.label, "选择文件夹")
            self.assertTrue(uploader.accept_directory)
            uploader.upload("reports/first.txt", b"First report", "text/plain")
            uploader.upload("reports/archive/second.txt", b"Second report", "text/plain")
            next(field for field in ui.text_input if field.label == "DeepSeek API Key").set_value("test-key")
            next(button for button in ui.button if button.label == "开始处理").click().run()
            self.assertFalse(ui.exception)
            state_path, = intake_paths()
            state = projects_mod.read(state_path)
            self.assertEqual([item["label"] for item in state["sources"]], ["first.txt", "second.txt"])

    def test_new_project_reports_each_missing_field(self):
        from streamlit.testing.v1 import AppTest
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            ui = AppTest.from_file(str(jobs_mod.ROOT/"streamlit_app.py")).run()
            ui.button(key="nav-new").click().run()
            next(b for b in ui.button if b.label=="创建研究项目").click().run()
            self.assertIn("请填写项目名称和研究问题", ui.error[0].value)
            self.assertFalse(ui.file_uploader)


class ModelTransportRobustness(unittest.TestCase):
    """Bounded DeepSeek retries keep the original cause; non-transient failures fail at once."""

    @staticmethod
    def response(status, content='{"ok": true}', headers=None):
        result = Mock(status_code=status, headers=headers or {})
        result.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        return result

    def post(self, *outcomes):
        session = host._session()
        return patch.object(session, "post", side_effect=list(outcomes)), patch.object(host.time, "sleep")

    def test_transient_connection_failures_retry_with_bounded_backoff(self):
        requests = host.requests
        post, sleep = self.post(requests.ConnectionError("reset"), requests.ConnectTimeout("connect"),
                                self.response(200))
        with post as sent, sleep as waited:
            self.assertEqual(host.model("test", {}, api_key="test-key"), {"ok": True})
        self.assertEqual(sent.call_count, 3)
        self.assertEqual([call.args[0] for call in waited.call_args_list], [2, 4])

    def test_exhausted_retries_keep_the_original_cause(self):
        requests = host.requests
        failure = requests.ConnectionError("ProxyError: tunnel closed")
        post, sleep = self.post(failure, failure, failure)
        with post as sent, sleep as waited, self.assertRaises(host.ModelTransportError) as raised:
            host.model("test", {}, api_key="test-key")
        self.assertEqual(sent.call_count, host.MAX_ATTEMPTS)
        self.assertEqual(waited.call_count, host.MAX_ATTEMPTS - 1)
        self.assertIn("已尝试 3 次", str(raised.exception))
        self.assertIs(raised.exception.__cause__, failure)
        state = {}
        jobs_mod.block_job(state, "synthesis_queued", raised.exception, "test-key")
        self.assertEqual(state["error"], str(raised.exception))
        self.assertEqual(state["error_type"], "ModelTransportError")
        self.assertIn("ConnectionError: ProxyError: tunnel closed", state["error_detail"])

    def test_server_errors_and_rate_limits_retry_honoring_capped_retry_after(self):
        post, sleep = self.post(self.response(503), self.response(429, headers={"Retry-After": "7"}),
                                self.response(200))
        with post as sent, sleep as waited:
            self.assertEqual(host.model("test", {}, api_key="test-key"), {"ok": True})
        self.assertEqual(sent.call_count, 3)
        self.assertEqual([call.args[0] for call in waited.call_args_list], [2, 7])
        limited = self.response(429, headers={"Retry-After": "600"})
        post, sleep = self.post(limited, limited, limited)
        with post, sleep as waited, self.assertRaisesRegex(host.ModelTransportError, "HTTP 429，已尝试 3 次"):
            host.model("test", {}, api_key="test-key")
        self.assertEqual([call.args[0] for call in waited.call_args_list], [30, 30])

    def test_non_transient_failures_are_not_retried(self):
        requests = host.requests
        cases = ((self.response(401), host.ModelAuthError, "API Key 无效"),
                 (self.response(402), host.ModelTransportError, "余额不足"),
                 (self.response(400), host.ModelTransportError, "HTTP 400"),
                 (requests.ReadTimeout("deadline"), host.ModelTimeoutError, "请求超时"),
                 (requests.exceptions.InvalidURL("bad"), host.ModelTransportError, "无法发送"))
        for outcome, error, message in cases:
            with self.subTest(error=message):
                post, sleep = self.post(outcome)
                with post as sent, sleep as waited, self.assertRaisesRegex(error, message) as raised:
                    host.model("test", {}, api_key="test-key")
                self.assertEqual(sent.call_count, 1)
                waited.assert_not_called()
                if isinstance(outcome, Exception):
                    self.assertIs(raised.exception.__cause__, outcome)
        self.assertFalse(issubclass(host.ModelTransportError, host.ModelAuthError))

    def test_blocked_job_hides_key_in_message_and_detail(self):
        key = "synthetic-test-api-key"
        try:
            try:
                raise OSError(f"proxy rejected {key}")
            except OSError as cause:
                raise host.ModelTransportError(f"无法连接 {key}") from cause
        except host.ModelTransportError as exc:
            state = {}
            jobs_mod.block_job(state, "selection_queued", exc, key)
        self.assertEqual((state["phase"], state["retry"]), ("blocked", "selection_queued"))
        self.assertEqual(state["error"], "无法连接 [密钥已隐藏]")
        self.assertEqual(state["error_detail"],
                         "ModelTransportError: 无法连接 [密钥已隐藏]\n← OSError: proxy rejected [密钥已隐藏]")

    def test_chatgpt_cli_quota_failure_keeps_reason_and_guides_resume(self):
        stderr_message = "Error: usage limit reached for this plan"
        event_message = "You’ve hit your usage limit. Try again tomorrow."
        event = json.dumps({"type": "turn.failed", "error": {"message": event_message}})
        for stdout, stderr, reason in (("", stderr_message, stderr_message),
                                       (event + "\ninvalid line", "", event_message)):
            with self.subTest(reason=reason):
                failed = Mock(returncode=1, stdout=stdout, stderr=stderr)
                with patch.object(chatgpt, "codex_process", return_value=("codex", {})), \
                        patch.object(chatgpt.subprocess, "run", return_value=failed), \
                        self.assertRaises(host.ModelTransportError) as raised:
                    chatgpt.generate("test", {})
                state = {}
                jobs_mod.block_job(state, "synthesis_queued", raised.exception, None)
                self.assertIn("订阅额度已用完", state["error"])
                self.assertIn("等待额度恢复后继续，或切换 AI 服务", state["error"])
                self.assertEqual(state["error_type"], "ModelQuotaError")
                self.assertIn(reason, state["error_detail"])

    def test_chatgpt_network_failure_does_not_show_quota_switch_guidance(self):
        failed = Mock(returncode=1, stdout="", stderr="Error: connection reset")
        with patch.object(chatgpt, "codex_process", return_value=("codex", {})), \
                patch.object(chatgpt.subprocess, "run", return_value=failed), \
                self.assertRaises(host.ModelTransportError) as raised:
            chatgpt.generate("test", {})
        self.assertNotIn("DeepSeek", str(raised.exception))

    def test_chatgpt_quota_probe_reads_subscription_windows(self):
        for usage, expected in ((100, False), (58, True), (None, None)):
            with self.subTest(usage=usage):
                process = MagicMock()
                process.__enter__.return_value = process
                process.stdout = iter([json.dumps({"id": 1, "result": {"rateLimits": {
                    "primary": {"usedPercent": 12}, "secondary": {"usedPercent": usage},
                }}})])
                with patch.object(chatgpt, "codex_process", return_value=("codex", {})), \
                        patch.object(chatgpt.subprocess, "Popen", return_value=process):
                    self.assertIs(chatgpt.quota_available(), expected)
                messages = process.stdin.write.call_args.args[0].splitlines()
                self.assertEqual(json.loads(messages[-1])["method"], "account/rateLimits/read")
                process.terminate.assert_called_once()

    def test_cassette_replays_auth_errors_as_auth_errors(self):
        with TemporaryDirectory() as scratch:
            path = Path(scratch) / "cassette.jsonl"
            failure = self.response(401)
            with patch.dict(os.environ, {"RESEARCH_MODEL_CASSETTE": f"record:{path}"}), \
                    patch.object(host._session(), "post", return_value=failure), \
                    self.assertRaises(host.ModelAuthError):
                host.model("test", {}, api_key="test-key")
            with patch.dict(os.environ, {"RESEARCH_MODEL_CASSETTE": f"replay:{path}"}), \
                    self.assertRaises(host.ModelAuthError):
                host.model("test", {}, api_key="test-key")

    def test_job_progress_counts_completed_model_calls_without_changing_identity(self):
        state = dict(provider="deepseek", ai_settings=projects_mod.resolve_ai_settings("deepseek"), phase="synthesis_queued")
        progress = jobs_mod.JobProgress()
        with patch.object(host, "model", return_value={"ok": True}) as model:
            plain = jobs_mod.job_generator(state, "test-key")
            counted = jobs_mod.job_generator(state, "test-key", progress=progress)
            counted("test", {})
            counted("test", {})
        self.assertEqual(counted.execution_identity, plain.execution_identity)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(progress.calls, 2)

    def test_resumed_extraction_counts_reused_batches(self):
        state = dict(provider="deepseek", ai_settings=projects_mod.resolve_ai_settings("deepseek"), phase="retrieve_queued")
        progress = jobs_mod.JobProgress()
        generate = jobs_mod.job_generator(state, "test-key", progress=progress)
        self.assertTrue(protocol_mod.uses_compact_atom_protocol(generate))
        calls_mod.note_reused(generate)
        calls_mod.note_reused(generate)
        self.assertEqual(progress.reused, 2)

    def test_balance_probe_and_terminal_failure_stop_new_calls(self):
        with patch.object(host.requests, "get", return_value=Mock(
                status_code=200, json=Mock(return_value={"is_available": False}))) as request:
            self.assertIs(host.balance_available("test-key"), False)
            self.assertFalse(request.call_args.kwargs["allow_redirects"])
        progress = jobs_mod.JobProgress()
        generate = progress.counted(Mock(side_effect=host.ModelBalanceError("余额不足")),
                                    phase="selection_queued")
        for _ in range(4):
            with self.assertRaises(host.ModelBalanceError):
                generate("选证", {})
        self.assertEqual(progress.calls, 1)
        self.assertEqual(generate.__wrapped__.call_count, 1)

    def test_balance_failure_cancels_another_request_during_transport_backoff(self):
        progress = jobs_mod.JobProgress()
        state = dict(provider="deepseek", ai_settings=projects_mod.resolve_ai_settings("deepseek"),
                     phase="synthesis_queued")
        generate = jobs_mod.job_generator(state, "test-key", progress=progress)
        post, _ = self.post(host.requests.ConnectionError("reset"))

        def other_request_reports_empty_balance(_seconds):
            progress.resource_error = host.ModelBalanceError("余额不足")

        with post as sent, patch.object(host.time, "sleep", other_request_reports_empty_balance), \
                self.assertRaisesRegex(host.ModelBalanceError, "余额不足"):
            generate("test", {})
        sent.assert_called_once()

    def test_step_timeout_is_applied_to_the_configured_transport(self):
        state = dict(provider="deepseek", ai_settings=projects_mod.resolve_ai_settings("deepseek"),
                     phase="synthesis_queued")
        with patch.dict(os.environ, {"RESEARCH_DEEPSEEK_SYNTHESIS_TIMEOUT": "240"}), \
                patch.object(host, "model", return_value={}) as transport:
            jobs_mod.job_generator(state, "test-key")("test", {})
        self.assertEqual(transport.call_args.kwargs["timeout"], 240)

    def test_timeout_and_network_backoff_are_bounded_and_locate_section(self):
        for error in (host.ModelTimeoutError, host.ModelNetworkError):
            transport = Mock(side_effect=error("连接中断"))
            progress = jobs_mod.JobProgress()
            generate = progress.counted(transport, phase="synthesis_queued")
            with patch.object(jobs_mod, "sleep") as wait, self.assertRaisesRegex(error, "分节复核 · 财政"):
                generate("COLLABORATION independent review.", {"input": {"section": "财政"}})
            wait.assert_called_once_with(2)
            self.assertEqual(progress.calls, 2)

    def test_switch_preserves_checkpoint_identity_and_uses_new_transport(self):
        state = dict(provider="deepseek", ai_settings=projects_mod.resolve_ai_settings("deepseek"),
                     phase="blocked", retry="synthesis_queued", synth_run="saved", model_calls=12)
        old = jobs_mod.job_generator(dict(state, phase=state["retry"]), "test-key")
        changes = projects_mod.resume_settings(state, "chatgpt", projects_mod.resolve_ai_settings("chatgpt"))
        jobs_mod.reset_execution(state, state["retry"], changes)
        resumed = dict(state, **changes)
        resumed["phase"] = state["retry"]
        with patch.object(chatgpt, "local_mode", return_value=True), \
                patch.object(chatgpt, "check_login"), \
                patch.object(chatgpt, "generate", return_value={"ok": True}) as transport:
            generate = jobs_mod.job_generator(resumed, None)
            self.assertEqual(generate("continue", {}), {"ok": True})
            self.assertEqual(transport.call_args.kwargs["model_name"], "gpt-6.1-terra")
        self.assertEqual(generate.execution_identity, old.execution_identity)
        self.assertEqual((resumed["synth_run"], resumed["model_calls"]), ("saved", 12))
        self.assertEqual(resumed["service_changes"][0]["previous"]["provider"], "deepseek")

    def test_empty_responses_share_the_bounded_attempt_budget(self):
        requests = host.requests
        for outcomes, error in (
                ((requests.ConnectionError("reset"), requests.ConnectionError("reset"), self.response(200, " ")),
                 host.InvalidModelOutput),
                ((self.response(200, " "), requests.ConnectionError("reset"), requests.ConnectionError("reset"),
                  self.response(200)), host.ModelTransportError)):
            with self.subTest(first=type(outcomes[0]).__name__):
                post, sleep = self.post(*outcomes)
                with post as sent, sleep, self.assertRaises(error):
                    host.model("test", {}, api_key="test-key")
                self.assertEqual(sent.call_count, host.MAX_ATTEMPTS)

    def test_retrieval_progress_counts_compact_extraction_calls(self):
        state = dict(provider="deepseek", ai_settings=projects_mod.resolve_ai_settings("deepseek"), phase="retrieve_queued")
        blocks = [dict(chunk_id="a", location="a", kind="paragraph", text="甲增长4%。")]
        payload = dict(target=blocks, adjacent=[], human_feedback=[], validation_feedback={})
        code = next(key for key, subtype in contracts_mod.COMPACT_SUBTYPES.items() if subtype == "变化数据")
        atom = dict(source_id="n1", claim="甲增长4%。", subjects=["甲"], why="增速", details=[],
                    relation_anchors=[], **{"class": code})
        progress = jobs_mod.JobProgress()
        with patch.object(host, "model", return_value=dict(reasons={"1": "数据"}, evidence=[atom])):
            plain = jobs_mod.job_generator(state, "test-key")
            generate = jobs_mod.job_generator(state, "test-key", progress=progress)
            generate(contracts_mod.EXTRACT_PROMPT, payload)
        self.assertEqual(generate.execution_identity, plain.execution_identity)
        self.assertEqual(progress.calls, 1)

    def test_background_worker_runs_one_job_per_folder_and_exposes_progress(self):
        worker = jobs_mod.BackgroundWorker()
        started, release = Event(), Event()
        calls = []

        def work(progress):
            calls.append(progress)
            started.set()
            release.wait(5)

        folder = Path("project")
        worker.submit(folder, work)
        self.assertTrue(started.wait(5))
        worker.submit(folder, work)
        self.assertIs(worker.progress(folder), calls[0])
        release.set()
        worker.pool.shutdown(wait=True)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(worker.progress(folder))


if __name__ == "__main__":
    unittest.main()
