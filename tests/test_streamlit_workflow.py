import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, get_ident
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook

from research_app import workflow as app

CREDENTIAL_SECRET = None if sys.platform == "win32" else "synthetic-test-deployment-secret"


class StreamlitWorkflow(unittest.TestCase):
    def setUp(self):
        if CREDENTIAL_SECRET:
            self.enterContext(patch.dict(os.environ, {"RESEARCH_LOCAL_KEY": CREDENTIAL_SECRET}))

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

    def test_windows_uses_bundled_codex_without_searching_path(self):
        with TemporaryDirectory() as scratch:
            executable = Path(scratch) / "codex.exe"
            with (
                patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "1"}),
                patch.object(sys, "platform", "win32"),
                patch.object(app.chatgpt, "BUNDLED_CODEX", executable),
                patch.object(app.chatgpt.shutil, "which") as search_path,
            ):
                with self.assertRaisesRegex(ValueError, "内置 Codex CLI"):
                    app.chatgpt.codex_process()
                executable.touch()
                self.assertEqual(app.chatgpt.codex_process()[0], str(executable))
                search_path.assert_not_called()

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
        with patch.object(app.host.requests, "post", side_effect=[blank, success, success]) as post:
            with self.assertRaisesRegex(ValueError, "API Key"):
                app.host.model("test", {}, api_key=None)
            self.assertFalse(post.called)
            self.assertEqual(app.host.model("test", {"source": "text"}, api_key="test-key"),
                             {"ok": True})
            self.assertEqual(post.call_count, 2)
            args, kwargs = post.call_args
            app.host.model("test", {}, api_key="test-key", model_name="deepseek-v4-pro",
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
        ), patch.object(app.BackgroundWorker, "submit"), \
                patch.object(app.host, "model", return_value={"fields": {}}) as generate:
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-new").click().run()
            self.assertIn("#### AI 相关设置", [heading.value for heading in ui.markdown])
            next(field for field in ui.text_input if field.label == "项目名称").set_value("Model settings")
            ui.file_uploader[0].upload("first.txt", b"Report", "text/plain")
            model = ui.selectbox(key="new-ai-deepseek-model")
            effort = ui.selectbox(key="new-ai-deepseek-effort")
            self.assertEqual((model.value, effort.value), ("deepseek-flash", "none"))
            model.set_value("deepseek-v4-pro")
            effort.set_value("high")
            next(field for field in ui.text_input if field.label == "项目 DeepSeek API Key").set_value("test-key")
            next(button for button in ui.button if button.label == "初始化项目").click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(any(widget.label == "AI 模型" for widget in ui.selectbox))
            state_path, = app.projects("local-dev")
            folder = state_path.parent
            state = app.read_project(folder)
            self.assertEqual(state["ai_settings"], {"model_name": "deepseek-v4-pro", "reasoning_effort": "high"})
            generate.assert_called_once()
            self.assertEqual(generate.call_args.kwargs, {"api_key": "test-key", **state["ai_settings"]})

    def test_long_material_initialization_sends_one_metadata_batch(self):
        lines = ["Cover title", *(f"Body paragraph {index}" for index in range(60)), "Publisher: Example Press"]
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = app.create("alice", "Long file", [("report.txt", "\n".join(lines).encode())], False)
            state = app.read_project(folder)
            generate = Mock(return_value={"fields": {}})
            app.bibliography(folder, state, generate)
            generate.assert_called_once()
            submitted = [row["text"] for row in generate.call_args.args[1]["blocks"]]
            self.assertLessEqual(len(submitted), 20)
            self.assertIn(lines[0], submitted)
            self.assertIn(lines[-1], submitted)

    def test_parse_warning_and_web_toggle_appear_in_inline_retrieval_form(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = app.create("local-dev", "Parse problems", [("report.txt", b"Report")], False)
            state = app.read_project(folder)
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            app.save(folder / "state.json", dict(state, phase="blocked", retry="retrieve_queued",
                     parse_issues=[{"source": "sources/001.txt", "reason": "无法读取正文"}]))
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(any(button.label == "开始检索" for button in ui.button))
            self.assertFalse(next(box for box in ui.checkbox if box.label == "AI 联网搜索").value)
            self.assertTrue(any("report.txt 解析未完成" in warning.value for warning in ui.warning))

    def test_web_search_fills_gaps_registers_sources_and_publishes_web_evidence(self):
        url = "https://example.org/research"
        quote = "The public research publication provides complementary evidence about the region's export strategy and outcomes."
        html = (f'<html><head><title>Public research</title></head><body><main>'
                f'<img src="chart.png"><p>{quote}</p></main></body></html>').encode()
        self.assertEqual(app.ingest.parse_html(html, url)["status"], "partial")

        def generate(instructions, payload):
            if "Identify information missing" in instructions:
                self.assertIn("Local report", payload["parsed_materials"][0]["excerpts"])
                return {"queries": ["region export strategy primary source"]}
            if "extraction pass" in instructions:
                return {"evidence": [dict(chunk_id=row["chunk_id"], quote=row["text"], quote_start=0,
                         summary=row["text"], topics=["exports"], geography="region", reference_period="unknown",
                         indicator="strategy", value=None, unit=None, basis=None, qualifier=None,
                         original_institution=None, publication_date=None, relevance="direct",
                         relevance_reason="The source discusses export strategy", relation_anchors=[],
                         information_type="分析解释", information_subtype="原因解释",
                         classification_reason="Strategy explanation", attribute_tags=[])
                         for row in payload["target"]],
                        "reasons": {row["chunk_id"]: "Relevant" for row in payload["target"]}}
            return {"reviews": {row["chunk_id"]: {"final_ids": [item["id"] for item in payload["first"]
                     if item["chunk_id"] == row["chunk_id"]], "numeric_dispositions": [],
                     "relevance_candidates": [], "unresolved": []}
                     for row in payload["chunks"]}}

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = app.create("alice", "Exports", [("report.txt", b"Local report")], False)
            state = app.read_project(folder)
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            state.update(retrieve_run="web-run", search_web=True, frozen_books=state["books"].copy(), scope={
                "subject": "Export strategy", "geography": "region", "period": "open",
                "dimensions": ["strategy"], "include": ["exports"], "exclude": ["unrelated sectors"],
                "relation_policy": "source_explicit", "context_policy": "necessary_only",
                "dependency": "document_local"})
            search = Mock(return_value=[url])
            with patch.object(app.host, "capture_public_html", return_value=(html, url, {"status": 200})):
                app.retrieve_job(folder, state, generate, search=search)
            search.assert_called_once_with(["region export strategy primary source"])
            self.assertEqual(state["phase"], "evidence_review")
            self.assertEqual(state["web_discovery"]["added"], 1)
            web_row = state["sources"][-1]
            self.assertEqual(web_row["url"], url)
            self.assertIn(web_row["source"], state["frozen_books"])
            _, audit, evidence, _ = app.retrieve.read_publication(folder, "web-run")
            web_evidence, = [row for row in evidence.values() if row.get("web_source")]
            self.assertEqual(web_evidence["quote"], quote)
            self.assertEqual(web_evidence["web_source"]["url"], url)
            self.assertEqual(web_evidence["web_source"]["capture_kind"], "article_excerpt")
            self.assertEqual(audit["evidence_count"], 2)
            report = (folder / "output" / "web-run" / "report.html").read_text(encoding="utf-8")
            self.assertIn(f'href="{url}"', report)
            self.assertIn("网页正文摘录", report)
            references = app.reference_rows({"units": [{"evidence_ids": [web_evidence["id"]]}]},
                                            evidence, state["frozen_books"])
            self.assertEqual(references[0]["url"], url)
            self.assertIn("网页正文摘录", references[0]["provenance"])
            state.update(retrieve_run="later", search_web=False)
            no_model = Mock(side_effect=AssertionError("Existing evidence should be reused"))
            app.retrieve_job(folder, state, no_model)
            no_model.assert_not_called()
            self.assertEqual(app.retrieve.read_publication(folder, "later")[1]["evidence_count"], 2)

    def test_deepseek_search_uses_existing_key_and_public_query(self):
        reply = Mock()
        reply.json.return_value = {"results": [{"url": "https://example.org/report"}]}
        with patch.object(app.host.requests, "post", return_value=reply) as post:
            self.assertEqual(app.host.search_web(["public export data"], api_key="project-key"),
                             ["https://example.org/report"])
        self.assertEqual(post.call_args.args, ("https://api.deepseek.com/v1/tools/search",))
        self.assertEqual(post.call_args.kwargs["json"], {"query": "public export data", "count": 5})
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer project-key")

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
        topic_subject = "UAE sales in 2026, including annual growth and excluding ads"
        repaired_passes = []

        def fake_model(system, data, *, api_key):
            self.assertEqual(api_key, "test-key")
            if "bibliographic" in system:
                block = data["blocks"][0]
                return {"fields": {"title": {"value": "Annual report", "quote": "Annual report",
                                             "chunk_id": block["chunk_id"]}}}
            if "extraction pass" in system:
                self.assertEqual(data["topic"]["contract"]["subject"], topic_subject)
                rows = data["target"]
                retry = data["validation_feedback"]
                is_supplement = any(row["text"] == "Supplementary report" for row in rows)
                if retry:
                    self.assertTrue(any("invalid relevance" in issue for issue in retry["issues"]))
                    self.assertEqual(retry["previous_batch"]["evidence"][0]["relevance"], "high")
                    repaired_passes.append(retry)
                return {"evidence": [dict(chunk_id=row["chunk_id"], quote="Sales recovered.",
                           quote_start=200, summary="Sales recovered", topics=["sales"],
                           geography="UAE", reference_period="unknown", indicator="sales",
                           value=None, unit=None, basis=None, qualifier=None,
                           original_institution=None, publication_date=None,
                           relevance="direct" if is_supplement or retry else "high",
                           relevance_reason="Sales is in scope", relation_anchors=[], context_for=None,
                           information_type="事实数据", information_subtype="变化数据",
                           classification_reason="Reported change", attribute_tags=[])
                           for row in rows if "Sales recovered." in row["text"]],
                        "reasons": {row["chunk_id"]: "Reviewed scope" for row in rows}}
            if "Compare the two" in system:
                for evidence in data["first"] + data["second"]:
                    expected = "Annual report" if evidence["source"] == "sources/001.txt" else "supplement.txt"
                    self.assertEqual(evidence["report_label"], expected)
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
                scope = {"subject": topic_subject, "geography": "UAE", "period": "2026",
                         "dimensions": ["sales"], "include": ["sales data"], "exclude": ["ads"],
                         "relation_policy": "source_explicit", "context_policy": "necessary_only",
                         "dependency": "document_local"}
                task = {"objective": "summarize sales", "language": "en",
                        "scope_confirmation": "Confirmed test scope.", "methods": ["thematic"]}
                app.mutate(folder, state["revision"], state["phase"], phase="retrieve_queued",
                           retrieve_run="retrieve", scope=scope,
                           frozen_books=state["books"], feedback=[])
                app.work_once(folder, "test-key")
                state = app.read(state_path)
                self.assertEqual(state["phase"], "evidence_review", state)
                _, audit, evidence, _ = app.retrieve.read_publication(folder, "retrieve")
                self.assertEqual(audit["evidence_count"], 1)
                self.assertEqual(len(repaired_passes), 2)
                self.assertEqual([row["summary"] for row in evidence.values()], ["Sales recovered"])
                self.assertEqual([row["report_label"] for row in evidence.values()], ["Annual report"])
                self.assertTrue(all("context_for" not in row for row in evidence.values()))
                self.assertNotIn("task", state)
                with self.assertRaises(ValueError):
                    app.mutate(folder, state["revision"] - 1, state["phase"], phase="synthesis_queued")
                app.mutate(folder, state["revision"], state["phase"], phase="synthesis_setup")
                app.mutate(folder, state["revision"] + 1, "synthesis_setup", phase="synthesis_queued",
                           synth_run="synth", task=task)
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

                supplement = b"Supplementary report\nSales recovered."
                app.append_sources(folder, state["revision"], [("supplement.txt", supplement)])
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
                self.assertEqual((folder / new_source).read_bytes(), supplement)
                for field in ("scope", "task", "frozen_books", "retrieve_run", "synth_run", "pending_upload"):
                    self.assertNotIn(field, reset)
                self.assertEqual(reset["history"], state["history"])
                self.assertEqual(app.read(folder / "output/synth/synthesis.json"), publication)
                history = dict(reset, **reset["history"][0])
                self.assertEqual(len(app.evidence_view(folder, history)), 1)

                confirmed_books = {source: dict(book, confirmed=True) for source, book in reset["books"].items()}
                app.mutate(folder, reset["revision"], reset["phase"], phase="retrieve_queued",
                           retrieve_run="retrieve-updated", scope=scope,
                           books=confirmed_books, frozen_books=confirmed_books)
                app.work_once(folder, "test-key")
                updated = app.read(state_path)
                self.assertEqual(updated["phase"], "evidence_review", updated)
                self.assertEqual({job["source"] for job, _, _ in app.evidence_view(folder, updated)},
                                 {"sources/001.txt", new_source})
                _, _, evidence, _ = app.retrieve.read_publication(folder, "retrieve-updated")
                self.assertEqual({row["source"]: row["report_label"] for row in evidence.values()},
                                 {"sources/001.txt": "Annual report", new_source: "supplement.txt"})

    def test_numeric_qualifier_comes_from_anchored_original_text(self):
        text = "约7%和26%\n实际增长9%\nTurnover 20%\nTurnover over 30%"
        document = app.ingest.parse_document(text.encode(), "sources/001.txt")
        chunks = document["chunks"]
        model = Mock(return_value={"evidence": [
            dict(chunk_id=chunks[0]["chunk_id"], quote=chunks[0]["text"], quote_start=0,
                 summary="Approximate growth", value="26", value_literal="26%", qualifier=None),
            dict(chunk_id=chunks[1]["chunk_id"], quote=chunks[1]["text"], quote_start=0,
                 summary="Actual growth", value="9", value_literal="9%", qualifier="约"),
            dict(chunk_id=chunks[2]["chunk_id"], quote=chunks[2]["text"], quote_start=0,
                 summary="Exact turnover", value="20", value_literal="20%", qualifier="over"),
            dict(chunk_id=chunks[3]["chunk_id"], quote=chunks[3]["text"], quote_start=0,
                 summary="Lower bound on turnover", value="30", value_literal="30%"),
        ], "reasons": {row["chunk_id"]: "Reviewed" for row in chunks}})
        evidence, _ = app.candidate_pass(document, chunks, [], {"hash": "test"}, "test", [], model,
                                         report_label="Sales")
        self.assertEqual([row["qualifier"] for row in evidence.values()], ["约", None, None, "over"])

    def test_candidate_pass_rechecks_only_chunks_missing_a_judgment(self):
        document = app.ingest.parse_document(b"Export strategy\nSource credits", "sources/001.txt")
        first, second = document["chunks"]
        model = Mock(side_effect=[
            {"evidence": [dict(chunk_id=first["chunk_id"], quote=first["text"], quote_start=0,
                               summary="Export strategy")], "reasons": {first["chunk_id"]: "Relevant"}},
            {"evidence": [], "reasons": {second["chunk_id"]: "Publication credits are outside the topic"}},
        ])
        on_missing = Mock()
        evidence, reasons = app.candidate_pass(document, document["chunks"], [], {"hash": "test"}, "test", [], model,
                                               report_label="Report", on_missing=on_missing)
        self.assertEqual([row["quote"] for row in evidence.values()], [first["text"]])
        self.assertEqual(list(reasons), [first["chunk_id"], second["chunk_id"]])
        retry = model.call_args.args[1]
        self.assertEqual(retry["target"], [second])
        self.assertEqual(retry["coverage_feedback"], {"missing_chunk_ids": [second["chunk_id"]]})
        on_missing.assert_called_once_with(missing=1, attempt=1)

    def test_interrupted_second_pass_resumes_with_saved_first_pass(self):
        document = app.ingest.parse_document(b"Publication credits", "sources/001.txt")
        chunk, = document["chunks"]
        cid = chunk["chunk_id"]
        first = {"evidence": [], "reasons": {cid: "First pass found publication credits"}}
        second = {"evidence": [], "reasons": {cid: "Second pass found publication credits"}}
        decision = {"reviews": {cid: {"final_ids": [], "numeric_dispositions": [],
                                      "relevance_candidates": [], "unresolved": []}}}
        stages = Mock()
        with TemporaryDirectory() as scratch:
            settings = {"report_label": "Report", "validation_feedback": None, "show_stage": stages,
                        "pass_checkpoint": Path(scratch) / "first-batch"}
            interrupted = Mock(side_effect=[first, ValueError("Connection interrupted")])
            with self.assertRaisesRegex(ValueError, "Connection interrupted"):
                app.extract_batch(document, [chunk], [], {"hash": "test"}, "test", [], interrupted, **settings)
            resumed = Mock(side_effect=[second, decision])
            stages.reset_mock()
            result = app.extract_batch(document, [chunk], [], {"hash": "test"}, "test", [], resumed, **settings)
        self.assertEqual(resumed.call_count, 2)
        self.assertEqual([call.args[0] for call in stages.call_args_list],
                         ["first_reused", "second_pass", "adjudication"])
        review, = result["reviews"]
        self.assertEqual(review["first_pass"]["reason"], first["reasons"][cid])
        self.assertEqual(review["second_pass"]["reason"], second["reasons"][cid])

    def test_adjudication_rechecks_only_omitted_review_rows(self):
        document = app.ingest.parse_document(b"Export strategy\nSource credits", "sources/001.txt")
        first, second = document["chunks"]
        empty_review = {"final_ids": [], "numeric_dispositions": [], "relevance_candidates": [], "unresolved": []}
        model = Mock(side_effect=[app.chatgpt.InvalidModelOutput("Malformed JSON"),
                                  {"reviews": [dict(empty_review, chunk_id=first["chunk_id"],
                                                    resolution="First reviewed")]},
                                  {"reviews": {second["chunk_id"]: dict(empty_review, resolution="Second reviewed")}}])
        progress = Mock()
        result = app.adjudicate_batch(document["chunks"], {}, {}, {"hash": "test"}, [], model, None, progress)
        self.assertEqual([result[row["chunk_id"]]["resolution"] for row in (first, second)],
                         ["First reviewed", "Second reviewed"])
        self.assertEqual(model.call_args.args[1]["chunks"], [second])
        progress.assert_called_with("adjudication_missing", missing=1, attempt=2)

    def test_parallel_retrieval_keeps_completed_batches_and_resumes_in_source_order(self):
        raw = b"\n".join([b"Publication credits"] * 25)
        document = app.ingest.parse_document(raw, "sources/001.txt")
        chunks = document["chunks"]
        job = {"topic_hash": "topic", "parse_checksum": "test-parse"}
        first_id, second_id = chunks[0]["chunk_id"], chunks[8]["chunk_id"]
        second_started = Event()
        first_failed = Event()
        calls = []
        writes = []
        writer = get_ident()

        def respond(instructions, payload):
            if "target" in payload:
                return {"evidence": [], "reasons": {row["chunk_id"]: "Out of scope"
                                                    for row in payload["target"]}}
            return {"reviews": {row["chunk_id"]: {"final_ids": [], "numeric_dispositions": [],
                                                  "relevance_candidates": [], "unresolved": []}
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

        def progress(_stage, *, active_batches, **_details):
            if [batch["batch"] for batch in active_batches] == [2]:
                first_failed.set()

        original_save = app.save

        def save(path, value):
            writes.append(get_ident())
            original_save(path, value)

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "2"}), \
                patch.object(app, "save", side_effect=save):
            checkpoint = Path(scratch) / "checkpoints"
            with self.assertRaisesRegex(ValueError, "Connection interrupted"):
                app.extract_bundle(document, job, {"hash": "topic"}, [], checkpoint, interrupted,
                                   report_label="Report", on_progress=progress)
            self.assertTrue((checkpoint / "0-passes" / "first.json").is_file())
            self.assertFalse((checkpoint / "0.json").exists())
            self.assertTrue((checkpoint / "8.json").is_file())
            self.assertFalse((checkpoint / "16-passes").exists())

            resumed_calls = []

            def resumed(instructions, payload):
                resumed_calls.append((payload.get("target") or payload["chunks"])[0]["chunk_id"])
                return respond(instructions, payload)

            bundle = app.extract_bundle(document, job, {"hash": "topic"}, [], checkpoint, resumed,
                                        report_label="Report", on_progress=Mock())
            self.assertEqual(resumed_calls.count(first_id), 2)
            self.assertNotIn(second_id, resumed_calls)
            self.assertEqual(len(resumed_calls), 8)
            self.assertEqual([row["chunk_id"] for row in bundle["reviews"]],
                             [row["chunk_id"] for row in chunks])
            self.assertEqual(set(writes), {writer})

    def test_retrieval_progress_shows_each_source_and_current_review_step(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit"):
            folder = app.create("local-dev", "Progress", [("first.txt", b"Report"), ("second.txt", b"Report")],
                                False, provider="chatgpt")
            state = app.read_project(folder)
            state.update(phase="retrieve_queued", progress={"done": 1, "total": 2, "stage": "scan",
                "documents": {"sources/001.txt": {"stage": "done"},
                              "sources/002.txt": {"stage": "second_missing", "batch": 2, "batches": 3,
                                                  "block_start": 9, "block_end": 16, "blocks": 20,
                                                  "missing": 2, "attempt": 1}}})
            app.save(folder / "state.json", state)
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.run()
            self.assertFalse(ui.exception)
            lines = [text.value for text in ui.text]
            self.assertTrue(any("first.txt · 本次证据校验完成" in line for line in lines))
            self.assertTrue(any("second.txt · 第 2 / 3 批 · 原文块 9–16 / 20 · 第二轮补查遗漏" in line
                                and "2 块待补查" in line for line in lines))

            old_batch = state["progress"]["documents"]["sources/002.txt"]
            state["progress"]["documents"]["sources/002.txt"] = {
                "stage": "batches", "completed_batches": 1, "batches": 3,
                "active_batches": [old_batch, dict(old_batch, stage="adjudication", batch=3,
                                                  block_start=17, block_end=20, missing=0)],
            }
            app.save(folder / "state.json", state)
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(any(item.proto.text == "已校验 1 / 3 批" for item in ui.get("progress")))
            lines = [text.value for text in ui.text]
            self.assertIn("second.txt · 第 3 / 3 批 · 原文块 17–20 / 20 · 对照两轮结果", lines)

    def test_subject_only_queues_retrieval_and_synthesis_is_configured_after_evidence_review(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit") as submit:
            folder = app.create("local-dev", "研究项目", [("report.txt", b"Annual report"),
                                ("notes.txt", b"Project notes")], False,
                                api_key="test-key", credential_secret=CREDENTIAL_SECRET)
            state_path = folder / "state.json"
            state = app.read_project(folder)
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            state["books"]["sources/001.txt"]["fields"]["title"] = {
                "value": "Annual report", "status": "原件提取", "source": "正文",
            }
            app.save(state_path, state)
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.run()

            def button(label):
                return next(widget for widget in ui.button if widget.label == label)

            def input_with_label(label):
                return next(widget for widget in ui.text_input if widget.label == label)

            def pending_notice():
                return next((panel for panel in ui.expander if panel.label == "待确认的资料信息"), None)

            self.assertFalse(ui.exception)
            self.assertIn("#### 研究范围", [heading.value for heading in ui.markdown])
            files = ui.radio(key=f"bibliography-source-{folder.name}")
            self.assertTrue(files.proto.horizontal)
            self.assertEqual(files.options, ["report.txt · 资料信息待确认", "notes.txt · 资料信息待确认"])
            self.assertIsNone(pending_notice())
            self.assertFalse(any(caption.value.endswith("份资料信息待确认。") for caption in ui.caption))
            self.assertTrue(any("点击「确认资料信息」后，文件显示「已确认」" in caption.value
                                for caption in ui.caption))
            self.assertNotIn("高级设置", [expander.label for expander in ui.expander])
            self.assertTrue({"地域 / 对象", "期间", "研究维度", "纳入范围", "排除范围"}
                            .isdisjoint(field.label for field in ui.text_input))
            self.assertNotIn("我已核对所填地域和期间与研究主题一致", [field.label for field in ui.checkbox])
            self.assertNotIn("综合目标与用途", [field.label for field in ui.text_area])

            subject = "2026 年阿联酋石油经济，重点看产量和出口，排除与石油无关的旅游数据"
            input_with_label("研究主题").set_value(subject)
            self.assertFalse(button("开始检索").proto.disabled)
            button("开始检索").click().run()
            notice = pending_notice()
            self.assertTrue(notice.proto.expanded)
            self.assertEqual([element.proto.body for element in notice.get("html")],
                             ["<strong>report.txt</strong>", "<strong>notes.txt</strong>"])
            self.assertIn("标题 · Annual report", notice.text[0].value)
            self.assertIn("作者 / 机构 · 暂无记录", notice.text[0].value)
            self.assertIn("标题 · 暂无记录", notice.text[1].value)
            self.assertEqual(app.read_project(folder), state)
            submit.assert_not_called()

            metadata_tab = next(tab for tab in ui.tabs if tab.label == "其他")
            next(widget for widget in metadata_tab.button if widget.label == "确认资料信息").click().run()
            self.assertTrue(app.read_project(folder)["books"]["sources/001.txt"]["confirmed"])
            self.assertEqual(ui.radio(key=f"bibliography-source-{folder.name}").options,
                             ["report.txt · 已确认", "notes.txt · 资料信息待确认"])
            self.assertEqual([element.proto.body for element in pending_notice().get("html")],
                             ["<strong>notes.txt</strong>"])
            ui.radio(key=f"bibliography-source-{folder.name}").set_value("sources/002.txt").run()
            metadata_tab = next(tab for tab in ui.tabs if tab.label == "其他")
            next(widget for widget in metadata_tab.button if widget.label == "确认资料信息").click().run()
            self.assertTrue(app.read_project(folder)["books"]["sources/002.txt"]["confirmed"])
            self.assertIsNone(pending_notice())
            self.assertEqual(input_with_label("研究主题").value, subject)

            input_with_label("研究主题").set_value(" ")
            button("开始检索").click().run()
            self.assertIn("请填写研究主题。", [error.value for error in ui.error])
            submit.assert_not_called()

            input_with_label("研究主题").set_value(subject)
            button("开始检索").click().run()
            self.assertFalse(ui.exception)
            queued = app.read_project(folder)
            self.assertEqual(queued["phase"], "retrieve_queued")
            self.assertNotIn("task", queued)
            scope = queued["scope"]
            self.assertEqual(scope, app.retrieve.normalized_contract(scope))
            self.assertEqual(scope["subject"], subject)
            self.assertIn("无额外限制", scope["geography"])
            self.assertIn("无额外限制", scope["period"])
            self.assertIn("按主题指定的维度检索", scope["dimensions"][0])
            self.assertIn("按主题指定的纳入范围检索", scope["include"][0])
            self.assertIn("主题明确排除的内容", scope["exclude"][0])
            submit.assert_called_with(folder, "test-key", queued["revision"])
            retrieval_submissions = submit.call_count

            def model(system, payload, *, api_key):
                if "extraction pass" in system:
                    return {"evidence": [dict(chunk_id=row["chunk_id"], quote="Annual report", quote_start=0,
                                summary="Annual report", topics=["report"], geography="unknown",
                                reference_period="unknown", indicator="report", value=None, unit=None,
                                basis=None, qualifier=None, original_institution=None, publication_date=None,
                                report_label="Annual report", relevance="direct", relevance_reason="In scope",
                                relation_anchors=[], information_type="事实事件", information_subtype="客观状态",
                                classification_reason="Describes the report", attribute_tags=[])
                            for row in payload["target"] if row["text"] == "Annual report"],
                            "reasons": {row["chunk_id"]: "Reviewed" for row in payload["target"]}}
                return {"reviews": {row["chunk_id"]: {
                                    "final_ids": [item["id"] for item in payload["first"] if item["chunk_id"] == row["chunk_id"]],
                                    "numeric_dispositions": [],
                                    "relevance_candidates": [], "unresolved": []} for row in payload["chunks"]}}

            with patch.object(app.host, "model", side_effect=model):
                app.work_once(folder, "test-key", queued["revision"])
            ui.run()
            setup = app.read_project(folder)
            self.assertEqual(setup["phase"], "evidence_review")
            self.assertFalse(ui.exception)
            self.assertIn("原子信息清单", [heading.value for heading in ui.subheader])
            self.assertEqual(ui.dataframe[0].value["信息点"].tolist(), ["Annual report"])
            self.assertTrue((folder / "output" / queued["retrieve_run"] / "evidence.jsonl").exists())
            self.assertNotIn("确认证据并设置综合任务", [widget.label for widget in ui.button])
            self.assertNotIn("task", setup)
            self.assertEqual(submit.call_count, retrieval_submissions)
            synthesis_tab = next(tab for tab in ui.tabs if tab.label == "信息综合")
            language = next(field for field in synthesis_tab.selectbox if field.label == "输出语言")
            methods = next(field for field in synthesis_tab.multiselect if field.label == "综合方法")
            self.assertEqual(language.value, "zh-CN")
            self.assertEqual(methods.value, ["thematic"])

            button("开始综合").click().run()
            self.assertIn("请填写综合目标与用途。", [error.value for error in ui.error])
            self.assertEqual(app.read_project(folder), setup)
            next(field for field in ui.text_area if field.label == "综合目标与用途").set_value("解释行业差异")
            next(field for field in ui.selectbox if field.label == "输出语言").select("en")
            next(field for field in ui.multiselect if field.label == "综合方法").set_value(["comparative"])
            button("开始综合").click().run()
            self.assertFalse(ui.exception)
            synthesis = app.read_project(folder)
            self.assertEqual(synthesis["phase"], "synthesis_queued")
            self.assertEqual(synthesis["retrieve_run"], queued["retrieve_run"])
            self.assertEqual(synthesis["scope"], scope)
            task = app.synthesize.task_config(synthesis["task"])
            self.assertEqual((task["objective"], task["language"], task["methods"]),
                             ("解释行业差异", "en", ["comparative"]))
            submit.assert_called_with(folder, "test-key", synthesis["revision"])
            self.assertEqual({call.args[2] for call in submit.call_args_list},
                             {queued["revision"], synthesis["revision"]})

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
            sections = ("<h3>资料搜索</h3>", "<h3>信息综合</h3>", "<h3>情报分析</h3>", "<h3>文稿写作</h3>",
                        "中国驻阿联酋大使馆经商处 | 国家发展改革委国家信息中心", '<img class="welcome-art"')
            self.assertEqual(sorted(sections, key=welcome.index), list(sections))
            self.assertNotIn("主要功能", welcome)
            self.assertNotIn("开发者信息：", welcome)
            self.assertEqual([button.key for button in ui.button], ["nav-home", "nav-new"])
            self.assertFalse(ui.sidebar.selectbox)
            self.assertFalse(ui.sidebar.text_input)
            ui.button(key="nav-home").click().run()
            self.assertEqual([heading.value for heading in ui.title], ["工作台"])
            ui.button(key=folder.name).click().run()
            self.assertFalse(ui.exception)
            self.assertEqual([tab.label for tab in ui.tabs],
                             ["资料搜索", "信息综合", "情报分析", "文稿写作", "文稿校对"])
            self.assertFalse(any("项目 AI 设置" in expander.label for expander in ui.expander))

    def test_workbench_prioritizes_pending_projects_and_shows_actionable_details(self):
        from bs4 import BeautifulSoup
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            waiting = app.create("local-dev", "资料待核对", [("report.docx", self.image_document())], False)
            waiting_path = waiting / "state.json"
            state = app.read(waiting_path)
            app.bibliography(waiting, state, lambda *_: {"fields": {}})
            meta, _ = app.ingest.images(self.image_document())[0]
            state["adapters"]["sources/001.docx"] = {
                "source_hash": state["sources"][0]["hash"],
                "images": [{**{field: meta[field] for field in ("location", "media_hash")},
                            "method": "visual_transcription", "status": "no_research_text",
                            "review_note": "已核对"}],
            }
            app.save(waiting_path, state)

            def make_project(name, phase, timestamp, **changes):
                folder = app.create("local-dev", name, [("report.txt", b"Report")], False)
                path = folder / "state.json"
                app.save(path, app.read(path) | {"phase": phase, **changes})
                os.utime(path, (timestamp, timestamp))
                return folder.name

            timestamp = waiting_path.stat().st_mtime
            drafting = make_project("稿件待审阅 & <说明>", "draft_review", timestamp + 1)
            processing = make_project("检索处理中", "retrieve_queued", timestamp + 2,
                                      progress={"done": 1, "total": 3})
            published = make_project("已完成报告", "published", timestamp + 3)
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-home").click().run()

            self.assertFalse(ui.exception)
            rendered = BeautifulSoup("".join(item.proto.body for item in ui.get("html")), "html.parser")
            cards = rendered.select(".workbench-project-copy")
            self.assertEqual([item.h3.get_text() for item in cards],
                             ["稿件待审阅 & <说明>", "资料待核对", "检索处理中", "已完成报告"])
            self.assertIn("4 个项目 · 2 个待你处理", [item.value for item in ui.caption])
            self.assertRegex(cards[0].p.get_text(), r"1 份资料 · .+ 更新")
            statuses = [card.select_one(".workbench-project-status").get_text(" ", strip=True) for card in cards]
            self.assertIn("信息核对 1 份资料信息待确认", statuses)
            self.assertFalse(any("张图片待核对" in status for status in statuses))
            self.assertIn("正在检索并校验证据 已验收 1 / 3 份资料", statuses)
            expected = ((drafting, "审阅稿件"), (waiting.name, "去核对"),
                        (processing, "查看进度"), (published, "查看成果"))
            self.assertEqual([(button.key, button.label) for button in ui.main.button],
                             [pair for project_id, action in expected for pair in
                              ((project_id, action), (f"delete-{project_id}", "删除项目"))])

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
            self.assertEqual(ui.button(key=waiting.name).label, "去核对")
            self.assertEqual(ui.button(key=queued.name).label, "查看进度")
            delete_key = "delete-" + waiting.name
            self.assertEqual(ui.button(key=delete_key).proto.type, "tertiary")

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
            self.assertFalse(any("DOI" in caption.value for caption in ui.caption))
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
            archive.writestr("word/media/second.png", raw_image.getvalue())

        return raw_document.getvalue()

    def test_image_review_requires_transcription_or_explicit_confirmation(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = app.create("local-dev", "图片核对", [("report.docx", self.image_document())], False)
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

    def test_chatgpt_image_is_attached_to_cli_and_parsed_as_text(self):
        raw, *_ = (image for _, image in app.ingest.images(self.image_document()))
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

        with patch.object(app.chatgpt, "check_login", return_value=("codex", {})), patch.object(
            app.chatgpt.subprocess, "run", side_effect=run
        ):
            self.assertEqual(app.chatgpt.transcribe_image(raw), expected)
            self.assertEqual(app.chatgpt.transcribe_image(raw, model_name="gpt-6.1-terra",
                                                         reasoning_effort="high"), expected)
        self.assertEqual(requests, [("gpt-6-luna", 'model_reasoning_effort="max"'),
                                    ("gpt-6.1-terra", 'model_reasoning_effort="high"')])

    def test_chatgpt_image_drafts_are_prefilled_and_editable_before_saving(self):
        import streamlit
        from streamlit.testing.v1 import AppTest

        first = "单位：%\n\n| 指标 | 2026e |\n| :--- | ---: |\n| 实际 GDP \\| 增速 | -1.6 |\n\n说明：初值"
        second = "原表单位：百分比"
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = app.create("local-dev", "图片识别", [("report.docx", self.image_document())],
                                False, provider="chatgpt")
            with patch.object(app.chatgpt, "generate", return_value={"fields": {}}), patch.object(
                app.chatgpt, "transcribe_image", side_effect=[first, second]
            ) as transcribe:
                app.work_once(folder, None)
                self.assertEqual(transcribe.call_count, 2)
            state_path = folder / "state.json"
            state = app.read(state_path)
            self.assertEqual(state["phase"], "bibliography_review")
            self.assertEqual(state["adapters"], {})
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"), default_timeout=12)
            ui.session_state["route"] = folder.name
            ui.run()
            self.assertFalse(ui.exception)
            warnings = [warning.value for warning in ui.warning]
            self.assertTrue(any("2 张图片的转录草稿已生成，等待核对" in warning for warning in warnings))
            self.assertFalse(any("unresolved visual:" in warning for warning in warnings))
            self.assertEqual(len(ui.dataframe), 1)
            self.assertEqual(ui.dataframe[0].value.iloc[0].tolist(), ["实际 GDP | 增速", "-1.6"])
            self.assertEqual([field.value for field in ui.text_area[:3]], ["单位：%", "说明：初值", second])
            self.assertNotIn("用 GPT 识别图片", [button.label for button in ui.button])
            self.assertNotIn("GPT 转录草稿。请对照原图核对后保存。", [caption.value for caption in ui.caption])
            image_tabs = [tab for tab in ui.tabs if tab.label in {"图片 1", "图片 2"}]
            self.assertEqual([len(tab.divider) for tab in image_tabs], [1, 1])
            self.assertEqual([checkbox.label for tab in image_tabs for checkbox in tab.checkbox], ["该图无需录入"] * 2)
            self.assertEqual(app.read(state_path)["adapters"], {})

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
            images = app.read(state_path)["adapters"]["sources/001.docx"]["images"]
            self.assertEqual([image["text"] for image in images], [edited, second])
            self.assertFalse(any("等待核对" in warning.value for warning in ui.warning))

    def test_saved_plain_text_chart_opens_as_an_editable_table(self):
        import streamlit
        from streamlit.testing.v1 import AppTest

        title = "2026年上半年迪拜各行业实际增长率"
        source_note = "数据来源：迪拜数据与统计机构"
        chart = "\n".join((title, "同比变化（%）", "医疗卫生与社会工作 +14.3%", "实际GDP -2.3%", source_note))
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            original = self.image_document()
            folder = app.create("local-dev", "统计图核对", [("report.docx", original)], False, provider="chatgpt")
            with patch.object(app.chatgpt, "generate", return_value={"fields": {}}), patch.object(
                app.chatgpt, "transcribe_image", side_effect=[chart, "普通图片说明"]
            ):
                app.work_once(folder, None)
            state_path = folder / "state.json"
            state = app.read(state_path)
            source = state["sources"][0]
            entries = []
            for (meta, _), text in zip(app.ingest.images(original), (chart, "普通图片说明"), strict=True):
                entries.append(dict(location=meta["location"], media_hash=meta["media_hash"], text=text,
                                    method="visual_transcription", status="transcribed", review_note="已核对"))
            state["adapters"][source["source"]] = dict(source_hash=source["hash"], images=entries)
            app.save(state_path, state)

            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual(len(ui.dataframe), 1)
            self.assertEqual(ui.dataframe[0].value.values.tolist(), [["医疗卫生与社会工作", "+14.3%"], ["实际GDP", "-2.3%"]])
            self.assertEqual([field.value for field in ui.text_area[:3]], [title, source_note, "普通图片说明"])
            self.assertEqual(app.read(state_path)["adapters"][source["source"]]["images"][0]["text"], chart)

            def edit_cell(frame, **options):
                updated = frame.copy()
                updated.iloc[1, 1] = "-2.4%"
                return updated

            with patch.object(streamlit, "data_editor", side_effect=edit_cell):
                next(button for button in ui.button if button.label == "保存图片核对结果").click().run()
            self.assertFalse(ui.exception)
            saved = app.read(state_path)["adapters"][source["source"]]["images"][0]["text"]
            self.assertIn("| 类别 | 同比变化（%） |\n| --- | ---: |", saved)
            self.assertIn("| 实际GDP | -2.4% |", saved)
            self.assertTrue(saved.startswith(title) and saved.endswith(source_note))
            ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.dataframe[0].value.iloc[1].tolist(), ["实际GDP", "-2.4%"])

    def test_legacy_chatgpt_image_drafts_are_queued_automatically_once(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit") as submit:
            folder = app.create("local-dev", "旧项目", [("report.docx", self.image_document())], False)
            state_path = folder / "state.json"
            state = app.read(state_path)
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            original_books = state["books"]
            source = state["sources"][0]
            first, *_ = app.ingest.images(self.image_document())
            meta = first[0]
            reviewed = {"location": meta["location"], "media_hash": meta["media_hash"],
                        "method": "visual_transcription", "status": "transcribed",
                        "review_note": "已核对", "text": "已保存的转录"}
            state.update(provider="chatgpt", adapters={source["source"]: {"source_hash": source["hash"],
                                                                         "images": [reviewed]}})
            app.save(state_path, state)

            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            with patch.object(app.chatgpt, "check_login"):
                ui.run()
            self.assertEqual(app.read(state_path)["phase"], "bibliography_queued")
            submit.assert_any_call(folder, None, 1)

            with patch.object(app.chatgpt, "generate") as generate, patch.object(
                app.chatgpt, "transcribe_image", side_effect=ValueError("暂时无法识别")
            ) as transcribe:
                app.work_once(folder, None, expected_revision=1)
                generate.assert_not_called()
                transcribe.assert_called_once()

            ui.run()
            ui.run()
            self.assertFalse(ui.exception)
            self.assertEqual(app.read(state_path)["phase"], "bibliography_review")
            self.assertEqual(app.read(state_path)["books"], original_books)
            self.assertEqual([field.value for field in ui.text_area[:2]], ["已保存的转录", ""])
            self.assertIn("暂时无法识别", [warning.value for warning in ui.warning])
            self.assertNotIn("用 GPT 识别图片", [button.label for button in ui.button])

    def test_identical_docx_uses_existing_image_drafts_and_enters_review(self):
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            original = self.image_document()
            folder = app.create("local-dev", "重复资料", [("report.docx", original)], False, provider="chatgpt")
            with patch.object(app.chatgpt, "generate", return_value={"fields": {}}), patch.object(
                app.chatgpt, "transcribe_image", side_effect=["第一张图", "第二张图"]
            ):
                app.work_once(folder, None)
            previous = app.read_project(folder)
            app.append_sources(folder, previous["revision"], [("copy.docx", original)])
            with patch.object(app.chatgpt, "generate", return_value={"fields": {}}), patch.object(
                app.chatgpt, "transcribe_image", return_value="不需要重新识别"
            ) as transcribe:
                app.work_once(folder, None)
                transcribe.assert_not_called()
            state = app.read_project(folder)
            first, second = [item["source"] for item in state["sources"]]
            self.assertEqual(state["image_drafts"][first], state["image_drafts"][second])
            self.assertEqual(state["phase"], "bibliography_review")

    def test_retrieve_reuses_saved_image_review_for_verified_identical_docx(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            original = self.image_document()
            folder = app.create("alice", "图表核对", [("report.docx", original), ("copy.docx", original)], False)
            state = app.read_project(folder)
            source, duplicate = state["sources"]
            images = [dict(location=meta["location"], media_hash=meta["media_hash"],
                           status="transcribed", method="visual_transcription",
                           review_note="已核对原图", text="经核对的转录") for meta, _ in app.ingest.images(original)]
            state["adapters"][source["source"]] = {"source_hash": source["hash"], "images": images}
            effective = app.retrieval_adapters(folder, state)
            self.assertEqual(effective[duplicate["source"]], effective[source["source"]])
            self.assertNotIn(duplicate["source"], state["adapters"])
            doc = app.parsed_upload(folder, duplicate["source"], effective[duplicate["source"]])
            self.assertEqual(doc["parse_status"], "parsed")
            self.assertTrue(all(item["resolved"] for item in doc["visuals"]))
            changed = original + b"changed document bytes"
            (folder / duplicate["source"]).write_bytes(changed)
            self.assertNotIn(duplicate["source"], app.retrieval_adapters(folder, state))

    def test_returned_image_job_does_not_requeue_the_same_missing_source(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit"), patch.object(app.chatgpt, "check_login"):
            folder = app.create("local-dev", "旧项目", [("report.docx", self.image_document())], False)
            path = folder / "state.json"
            state = app.read_project(folder)
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            app.save(path, state | {"provider": "chatgpt"})
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.run()
            queued = app.read_project(folder)
            self.assertEqual(queued["phase"], "bibliography_queued")
            # Simulate a worker finishing the phase without filling the missing drafts.
            app.mutate(folder, queued["revision"], queued["phase"], phase="bibliography_review")
            ui.run()
            self.assertEqual(app.read_project(folder)["phase"], "bibliography_review")
            self.assertIn("#### 资料信息", [heading.value for heading in ui.markdown])

    def test_cloud_access_without_login_or_secrets(self):
        import streamlit
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "0"}
        ), patch.object(streamlit, "secrets", {}), patch.object(streamlit, "user", {}):
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            self.assertFalse(ui.exception)
            self.assertEqual([heading.value for heading in ui.title], ["工作台"])
            self.assertFalse(any(button.label in {"登录", "退出登录"} for button in ui.button))
            ui.button(key="nav-new").click().run()
            self.assertNotIn("new-ai-provider", [field.key for field in ui.selectbox])
            self.assertEqual(ui.selectbox(key="new-ai-deepseek-model").value, app.host.MODEL)
            self.assertTrue(any(field.label == "项目 DeepSeek API Key" for field in ui.text_input))

    def test_cloud_session_isolation_and_encrypted_credentials(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "0"}
        ), patch.object(app.host, "model", return_value={"fields": {}}), patch.object(app.host, "lookup", return_value=([], "")):
            first = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            token = first.session_state["_workspace_token"]
            owner = "anonymous:" + token
            first.button(key="nav-new").click().run()
            next(field for field in first.text_input if field.label == "项目名称").set_value("Private session")
            first.file_uploader[0].upload("example.txt", b"Test report", "text/plain")
            next(field for field in first.text_input if field.label == "项目 DeepSeek API Key").set_value("test-key")
            next(button for button in first.button if button.label == "初始化项目").click().run()
            self.assertFalse(first.exception)
            folder = app.projects(owner)[0].parent
            self.assertEqual(first.session_state["_workspace_token"], token)
            self.assertEqual(app.read_project_key(folder, token), "test-key")
            self.assertNotIn(b"test-key", (folder / ".deepseek-key").read_bytes())
            self.assertEqual(app.read_project(folder)["phase"], "bibliography_review")

            second = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            second_token = second.session_state["_workspace_token"]
            self.assertNotEqual(token, second_token)
            self.assertFalse(app.projects("anonymous:" + second_token))
            self.assertIsNone(app.read_project_key(folder, second_token))
            second.session_state["route"] = folder.name
            second.run()
            self.assertFalse(second.exception)
            self.assertEqual([heading.value for heading in second.title], ["工作台"])
            self.assertFalse(any(button.key == folder.name for button in second.button))
            self.assertTrue(folder.exists())

    def test_cloud_reset_preserves_workspace_identity(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "0"}
        ):
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            token = ui.session_state["_workspace_token"]
            owner = "anonymous:" + token
            folder = app.create(owner, "待清空项目", [("original.txt", b"Original report")], False)
            other = app.create(owner, "其他项目", [("other.txt", b"Other report")], False,
                               api_key="other-key", credential_secret=token)
            state = app.read(folder / "state.json")
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            app.save(folder / "state.json", state)
            ui.session_state["route"] = folder.name
            ui.run()
            ui.main.button[-1].click().run()
            next(button for button in ui.button if button.label == "清空并返回项目设置").click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(folder.exists())
            self.assertEqual(ui.session_state["_workspace_token"], token)
            self.assertEqual(app.projects(owner), [other / "state.json"])
            self.assertEqual(app.read_project_key(other, token), "other-key")

    def test_new_project_requires_an_ai_key_before_initialization(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.host, "model", return_value={"fields": {}}), patch.object(app.host, "lookup", return_value=([], "")):
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            ui.button(key="nav-new").click().run()
            self.assertFalse(ui.checkbox)
            next(field for field in ui.text_input if field.label == "项目名称").set_value("AI project")
            ui.file_uploader[0].upload("example.txt", b"Test report", "text/plain")
            next(button for button in ui.button if button.label == "初始化项目").click().run()
            self.assertEqual(ui.error[0].value, "请填写项目的 DeepSeek API Key。")
            self.assertFalse(app.projects("local-dev"))

            next(field for field in ui.text_input if field.label == "项目 DeepSeek API Key").set_value("test-key")
            next(button for button in ui.button if button.label == "初始化项目").click().run()
            self.assertFalse(ui.exception)
            state_path, = app.projects("local-dev")
            self.assertEqual(state_path.parent.name, ui.session_state["route"])
            state = app.read(state_path)
            self.assertEqual(state["phase"], "bibliography_review")
            self.assertTrue(state["online"])

    def test_initialization_errors_stay_on_form_and_retry(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "0"}
        ), patch.object(app.host, "lookup", return_value=([], "")), patch.object(
            app.host, "model", side_effect=ValueError("DeepSeek API Key 无效，请更新后重试")
        ) as model:
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            owner = "anonymous:" + ui.session_state["_workspace_token"]
            ui.button(key="nav-new").click().run()
            next(field for field in ui.text_input if field.label == "项目名称").set_value("Retry project")
            ui.file_uploader[0].upload("example.txt", b"Test report", "text/plain")
            next(field for field in ui.text_input if field.label == "项目 DeepSeek API Key").set_value("bad-key")

            def submit():
                next(button for button in ui.button if button.label == "初始化项目").click().run()

            submit()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.session_state["route"], "new")
            self.assertIn("DeepSeek API Key 无效", ui.error[0].value)
            self.assertFalse(app.projects(owner))
            self.assertFalse(list(app.owner_folder(owner).iterdir()))
            self.assertEqual(next(field.value for field in ui.text_input if field.label == "项目名称"), "Retry project")

            model.side_effect = RuntimeError("bad-key transport failure")
            submit()
            self.assertFalse(ui.exception)
            self.assertNotIn("bad-key", ui.error[0].value)
            self.assertFalse(app.projects(owner))

            model.side_effect = None
            model.return_value = {"fields": {}}
            next(field for field in ui.text_input if field.label == "项目 DeepSeek API Key").set_value("correct-key")
            submit()
            self.assertFalse(ui.exception)
            path, = app.projects(owner)
            self.assertEqual(ui.session_state["route"], path.parent.name)
            self.assertEqual(app.read(path)["phase"], "bibliography_review")
            self.assertEqual(app.read_project_key(path.parent, ui.session_state["_workspace_token"]), "correct-key")

    def test_initialization_rolls_back_partial_results_and_storage_failure(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}), patch.object(
            app.host, "lookup", return_value=([], "")
        ), patch.object(app.host, "model", side_effect=[{"fields": {}}, ValueError("second source failed")]):
            args = dict(provider="deepseek", api_key="test-key", credential_secret="test-secret")
            with self.assertRaisesRegex(ValueError, "second source failed"):
                app.initialize("alice", "Example", [("one.txt", b"One"), ("two.txt", b"Two")], **args)
            self.assertFalse(app.projects("alice"))
            self.assertFalse(list(app.owner_folder("alice").iterdir()))
            with patch.object(app, "save_project_key", side_effect=OSError("disk failure")):
                with self.assertRaises(OSError):
                    app.initialize("alice", "Example", [("one.txt", b"One")], **args)
            self.assertFalse(list(app.owner_folder("alice").iterdir()))

    def test_each_project_keeps_its_provider_and_key(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.host, "model", return_value={"fields": {}}), patch.object(app.host, "lookup", return_value=([], "")), patch.object(app.chatgpt, "generate", return_value={"fields": {}}), patch.object(
            app.chatgpt, "check_login"
        ), patch.object(app.chatgpt, "start_browser_login") as login:
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py")).run()
            for provider in ("chatgpt", "deepseek"):
                ui.button(key="nav-new").click().run()
                next(field for field in ui.text_input if field.label == "项目名称").set_value(provider)
                ui.file_uploader[0].upload("example.txt", b"Test report", "text/plain")
                ui.selectbox(key="new-ai-provider").select(provider).run()
                if provider == "chatgpt":
                    self.assertEqual(ui.selectbox(key="new-ai-chatgpt-model").value, "gpt-6-luna")
                    self.assertEqual(ui.selectbox(key="new-ai-chatgpt-effort").value, "max")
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
        ), patch.object(app.host, "model", return_value={"fields": {}}), patch.object(app.host, "lookup", return_value=([], "")):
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

    def test_return_to_settings_waits_for_background_processing(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = app.create("local-dev", "正在提取", [("source.txt", b"Report")], False)
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.run()
            button_key = "settings-" + folder.name
            self.assertTrue(ui.button(key=button_key).proto.disabled)

            with patch.object(app.host, "model", return_value={"fields": {}}):
                app.work_once(folder, "test-key")
            ui.run()
            self.assertFalse(ui.button(key=button_key).proto.disabled)
            ui.button(key=button_key).click().run()
            state = app.read_project(folder)
            app.mutate(folder, state["revision"], state["phase"], phase="bibliography_queued")
            next(button for button in ui.button if button.label == "清空并返回项目设置").click().run()
            self.assertIn("项目正在处理，任务结束后才能返回项目设置。", [error.value for error in ui.error])
            self.assertEqual(app.read_project(folder)["phase"], "bibliography_queued")
            self.assertEqual(ui.session_state["route"], folder.name)

    def test_return_to_settings_clears_only_the_confirmed_project(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            folder = app.create("local-dev", "待清空项目", [("original.txt", b"Original report")], False,
                                api_key="saved-key", credential_secret=CREDENTIAL_SECRET)
            other = app.create("local-dev", "其他项目", [("other.txt", b"Other report")], False)
            state = app.read(folder / "state.json")
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            app.save(folder / "state.json", state)
            (folder / "published.md").write_text("Prior results", encoding="utf-8")
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.session_state["project_keys"] = {folder.name: "legacy-key", other.name: "other-key"}
            ui.run()
            self.assertEqual(ui.main.button[-1].label, "返回项目设置")
            ui.main.button[-1].click().run()
            self.assertTrue(folder.exists())
            next(button for button in ui.button if button.label == "取消").click().run()
            self.assertTrue(folder.exists())
            self.assertEqual(app.read_project_key(folder, CREDENTIAL_SECRET), "saved-key")

            ui.main.button[-1].click().run()
            next(button for button in ui.button if button.label == "清空并返回项目设置").click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(folder.exists())
            self.assertEqual(app.projects("local-dev"), [other / "state.json"])
            self.assertEqual(ui.session_state["route"], "new")
            self.assertEqual(ui.session_state["project_keys"], {other.name: "other-key"})
            self.assertEqual(ui.header[0].value, "新建项目")
            self.assertEqual(ui.selectbox(key="new-ai-provider").value, "deepseek")
            self.assertEqual({field.label: field.value for field in ui.text_input},
                             {"项目名称": "", "项目 DeepSeek API Key": ""})
            next(button for button in ui.button if button.label == "初始化项目").click().run()
            self.assertIn("请上传资料", [error.value for error in ui.error])

    def test_adding_materials_uploads_automatically_and_waits_for_processing(self):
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
            self.assertNotIn("信息核对", [heading.value for heading in ui.subheader])
            headings = [heading.value for heading in ui.markdown if heading.value.startswith("#### ")]
            self.assertEqual(headings, ["#### 项目资料", "#### 图表转录", "#### 资料信息", "#### 研究范围"])
            uploader = ui.file_uploader[0]
            self.assertEqual(uploader.label, "添加资料")
            self.assertIn("1 份资料", [caption.value for caption in ui.caption])
            self.assertFalse(uploader.proto.disabled)
            self.assertNotIn("补充资料", [button.label for button in ui.button])
            self.assertEqual(app.read(path), original)

            uploader.upload("invalid.txt", b"", "text/plain").run()
            self.assertIn("空文件", ui.error[0].value)
            self.assertEqual(app.read(path), original)
            ui.file_uploader[0].clear().upload("additional.txt", b"Additional report", "text/plain").run()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.session_state["route"], folder.name)
            queued = app.read(path)
            self.assertEqual(queued["phase"], "bibliography_queued")
            self.assertTrue(queued["pending_upload"])
            self.assertFalse(ui.file_uploader)
            with self.assertRaisesRegex(ValueError, "处理完成后"):
                app.append_sources(folder, queued["revision"], [("too-early.txt", b"Not queued")])
            self.assertEqual(app.read(path), queued)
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
            self.assertIn("#### 资料信息", [heading.value for heading in ui.markdown])
            self.assertEqual(app.projects("local-dev"), [path])
            updated = app.read(path)
            self.assertTrue(updated["online"])
            self.assertEqual([row["label"] for row in updated["sources"]], ["original.txt", "additional.txt"])
            additional = updated["books"][updated["sources"][-1]["source"]]
            self.assertEqual(additional["fields"]["title"]["value"], "Additional report")
            self.assertFalse(ui.file_uploader[0].proto.disabled)
            ui.file_uploader[0].upload("next.txt", b"Next report", "text/plain").run()
            update = app.read(path)
            self.assertEqual([row["label"] for row in update["sources"]],
                             ["original.txt", "additional.txt", "next.txt"])
            self.assertFalse(ui.file_uploader)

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
