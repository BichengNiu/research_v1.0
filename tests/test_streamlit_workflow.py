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
from test_atom_workflow import extract_bundle

CREDENTIAL_SECRET = None if sys.platform == "win32" else "synthetic-test-deployment-secret"


def fixture_collaboration(generate, prompt, data, **options):
    result = generate(prompt, data)
    if options.get("audit") is not None:
        options["audit"].update(receipt_hash=app.common.key(["synthetic fixture", result]),
                                result_hash=app.common.key(result))
    return result


class StreamlitWorkflow(unittest.TestCase):
    def setUp(self):
        # These fixtures test stage contracts; collaboration itself is exercised by dedicated integration tests.
        self.enterContext(patch.object(app.collaboration, "run", side_effect=fixture_collaboration))
        if CREDENTIAL_SECRET:
            self.enterContext(patch.dict(os.environ, {"RESEARCH_LOCAL_KEY": CREDENTIAL_SECRET}))

    def test_initialization_confirms_clear_books_and_flags_conflicts(self):
        def extract(_instructions, payload, *, api_key, **settings):
            first, second = payload["blocks"]
            return {"source_type": "report", "fields": {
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
                self.assertTrue(state["books"]["sources/002.txt"]["confirmed"])
                self.assertTrue(app.lookup_book(state["books"]["sources/001.txt"])["confirmed"])
                self.assertFalse(app.lookup_book(state["books"]["sources/002.txt"])["confirmed"])

    def test_codex_provider_is_available_only_locally(self):
        def metadata(_instructions, payload, **settings):
            chunk = payload["blocks"][0]
            return {"fields": {"title": {"value": "Report", "chunk_id": chunk["chunk_id"],
                              "quote": "Report"}}}

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            with patch.object(app.chatgpt, "generate", side_effect=metadata) as generate, patch.object(app.chatgpt, "check_login") as login:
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
                    login.assert_called_once()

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


    def test_deepseek_malformed_and_truncated_outputs_share_error_contract(self):
        for reason, content, expected in (("stop", "{", app.host.InvalidModelOutput),
                                          ("length", "{", app.host.OutputTruncated)):
            response = Mock(status_code=200)
            response.json.return_value = {"choices": [{"finish_reason": reason, "message": {"content": content}}]}
            with patch.object(app.host._session(), "post", return_value=response), self.assertRaises(expected):
                app.host.model("test", {}, api_key="test-key")
        self.assertIs(app.chatgpt.InvalidModelOutput, app.host.InvalidModelOutput)

    def test_deepseek_transport_uses_supplied_key_and_retries_empty_json(self):
        blank = Mock(status_code=200)
        blank.json.return_value = {"choices": [{"finish_reason": "stop",
                                               "message": {"content": " "}}]}
        success = Mock(status_code=200)
        success.json.return_value = {"choices": [{"finish_reason": "stop",
                                                  "message": {"content": '{"ok": true}'}}]}
        with patch.object(app.host._session(), "post", side_effect=[blank, success, success]) as post:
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

    def test_parse_warning_appears_in_inline_extraction_form(self):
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
            self.assertTrue(any(button.label == "开始提取" for button in ui.button))
            self.assertNotIn("研究主题", [field.label for field in ui.text_input])
            self.assertTrue(any("report.txt 解析未完成" in warning.value for warning in ui.warning))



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
        def fake_model(system, data, *, api_key, **settings):
            self.assertEqual(api_key, "test-key")
            if "bibliographic" in system:
                block = data["blocks"][0]
                return {"fields": {"title": {"value": "Annual report", "quote": "Annual report",
                                             "chunk_id": block["chunk_id"]}}}
            if "taxonomy" in data and "first" not in data:
                code = next(key for key, subtype in app.COMPACT_SUBTYPES.items() if subtype == "变化数据")
                return {"evidence": [dict(block=block, quote=excerpt, claim="Sales recovered",
                                           subjects=["sales"], number=None, why="Reported change",
                                           details=[dict(field="geography", value="UAE"),
                                                    dict(field="indicator", value="sales")],
                                           relation_anchors=[], **{"class": code})
                                    for block, row in data["target"].items()
                                    for excerpt, text in row["excerpts"].items() if "Sales recovered." in text],
                        "reasons": {block: "Reviewed" for block in data["target"]}}
            if "taxonomy" in data and "first" in data:
                return {"reviews": {block: dict(reason="Checked", reject=[], add=[], numbers=[], unresolved=[])
                                    for block in data["target"]}}
            if "Compare each target atom" in system:
                return {"decisions": {eid: dict(relation="pending", related_ids=[], increment="", reason="Independence not established")
                                      for eid in data["targets"]}}
            if "Select evidence" in system:
                if "first" in data:
                    return {"reviewed_ids": list(data["first"]), "changes": {}}
                return {"decisions": {row["id"]: {"role": "direct", "reason": "Fixture"}
                                      for row in data["atoms"]}}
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
                task = {"objective": "summarize sales", "language": "en",
                        "scope_confirmation": "Confirmed test scope.", "methods": ["thematic"]}
                with self.assertRaisesRegex(ValueError, "请先确认"):
                    app.mutate(folder, state["revision"], state["phase"], phase="retrieve_queued")
                state["books"]["sources/001.txt"]["confirmed"] = True
                app.mutate(folder, state["revision"], state["phase"], phase="retrieve_queued",
                           retrieve_run="retrieve", books=state["books"],
                           frozen_books=state["books"], feedback=[])
                app.work_once(folder, "test-key")
                state = app.read(state_path)
                self.assertEqual(state["phase"], "evidence_review", state)
                _, audit, evidence, _ = app.retrieve.read_publication(folder, "retrieve")
                self.assertEqual(audit["evidence_count"], 1)
                self.assertEqual([row["summary"] for row in evidence.values()], ["Sales recovered"])
                self.assertEqual([row["report_label"] for row in evidence.values()], ["annual.txt"])
                self.assertTrue(all("context_for" not in row for row in evidence.values()))
                self.assertNotIn("task", state)
                with self.assertRaises(ValueError):
                    app.mutate(folder, state["revision"] - 1, state["phase"], phase="synthesis_queued")
                selection = app.new_selection(folder, state["catalog_run"], task["objective"])
                app.mutate(folder, state["revision"], state["phase"], phase="synthesis_queued",
                           synth_run="synth", task=task, retrieve_run=selection["run"],
                           synthesis_selection=selection)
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
                self.assertEqual(len(app.retrieve.read_publication(folder, history["retrieve_run"])[0]["jobs"]), 1)

                confirmed_books = {source: dict(book, confirmed=True) for source, book in reset["books"].items()}
                app.mutate(folder, reset["revision"], reset["phase"], phase="retrieve_queued",
                           retrieve_run="retrieve-updated",
                           books=confirmed_books, frozen_books=confirmed_books)
                app.work_once(folder, "test-key")
                updated = app.read(state_path)
                self.assertEqual(updated["phase"], "evidence_review", updated)
                self.assertEqual({job["source"] for job in app.retrieve.read_publication(folder, updated["catalog_run"])[0]["jobs"]},
                                 {"sources/001.txt", new_source})
                _, _, evidence, _ = app.retrieve.read_publication(folder, "retrieve-updated")
                self.assertEqual({row["source"]: row["report_label"] for row in evidence.values()},
                                 {"sources/001.txt": "annual.txt", new_source: "supplement.txt"})
                delta = app.increments.read_assessment(folder, "retrieve-updated")
                self.assertEqual(delta["base_run"], "retrieve")
                self.assertEqual(len(delta["decisions"]), 1)
                self.assertNotIn("increment_base", updated)

    def test_numeric_qualifier_comes_from_anchored_original_text(self):
        text = "约7%和26%\n实际增长9%\nTurnover 20%\nTurnover over 30%"
        document = app.ingest.parse_document(text.encode(), "sources/001.txt")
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
        evidence, _ = app.candidate_pass(document, chunks, [], [], model,
                                         report_label="Sales")
        self.assertEqual([row["qualifier"] for row in evidence.values()], ["约", None, None, "over"])

    def test_retry_context_preserves_explicit_reference_without_unrelated_text(self):
        document = app.ingest.parse_document(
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
        app.candidate_pass(document, chunks, [], [], model, report_label="Report")
        self.assertEqual(len(calls), 2)
        visible = {row["chunk_id"] for row in calls[1]["adjacent"]}
        self.assertIn(chunks[0]["chunk_id"], visible)
        self.assertIn(chunks[-2]["chunk_id"], visible)
        self.assertNotIn(chunks[15]["chunk_id"], visible)

    def test_candidate_pass_rechecks_only_chunks_missing_a_judgment(self):
        document = app.ingest.parse_document(b"Export strategy\nSource credits", "sources/001.txt")
        first, second = document["chunks"]
        model = Mock(side_effect=[
            {"evidence": [dict(chunk_id=first["chunk_id"], quote=first["text"], quote_start=0,
                               summary="Export strategy")], "reasons": {first["chunk_id"]: "Relevant"}},
            {"evidence": [], "reasons": {second["chunk_id"]: "Publication credits are outside the topic"}},
        ])
        on_missing = Mock()
        evidence, reasons = app.candidate_pass(document, document["chunks"], [], [], model,
                                               report_label="Report", on_missing=on_missing)
        self.assertEqual([row["quote"] for row in evidence.values()], [first["text"]])
        self.assertEqual(list(reasons), [first["chunk_id"], second["chunk_id"]])
        retry = model.call_args.args[1]
        self.assertEqual(retry["target"], [app.model_block(second)])
        self.assertEqual(retry["coverage_feedback"], {"missing_chunk_ids": [second["chunk_id"]]})
        on_missing.assert_called_once_with(missing=1, attempt=1)



    def test_parallel_retrieval_keeps_completed_batches_and_resumes_in_source_order(self):
        raw = b"\n".join([b"Publication credits"] * 65)
        document = app.ingest.parse_document(raw, "sources/001.txt")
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

        original_save = app.common.save_record

        def save(path, value, **options):
            if path.parent == records:
                writes.append(get_ident())
            original_save(path, value, **options)

        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "2"}), \
                patch.object(app, "ATOM_OUTPUT_TOKENS", 20 * app.atom_output_estimate({"text": "Publication credits"}, 0)), \
                patch.object(app.common, "save_record", side_effect=save):
            checkpoint = Path(scratch) / "checkpoints"
            records = app.atom_checkpoint(checkpoint, job, [], interrupted, "Report")
            with self.assertRaisesRegex(ValueError, "Connection interrupted"):
                extract_bundle(document, job, [], checkpoint, interrupted,
                                   report_label="Report", on_progress=progress)
            self.assertIn("first", app.common.load_record(records / "0.json"))
            second_record = app.common.load_record(records / "20.json")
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
            raise app.host.OutputTruncated("provider output limit")
        with self.assertRaises(app.BatchReviewError):
            app.complete_blocks([{"chunk_id": "one"}], evaluate, lambda *_: None, "failed")
        self.assertEqual(calls, [0])

    def test_model_timeout_splits_once_and_keeps_other_batches_running(self):
        raw = b"\n".join([b"Publication credits"] * 45)
        document = app.ingest.parse_document(raw, "sources/001.txt")
        ids = [row["chunk_id"] for row in document["chunks"]]
        job = {"parse_checksum": "timeout-test"}
        for failing_stage in ("extract", "review"):
            with self.subTest(stage=failing_stage), TemporaryDirectory() as scratch, patch.dict(
                os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "1"}
            ), patch.object(app, "ATOM_OUTPUT_TOKENS", 20 * app.atom_output_estimate({"text": "Publication credits"}, 0)):
                checkpoint = Path(scratch)
                progress, interrupted, resumed = [], [], []

                def respond(prompt, payload, *, timeout=None, fail=True):
                    stage = "extract" if "target" in payload else "review"
                    group = [row["chunk_id"] for row in payload.get("target", payload.get("chunks"))]
                    (interrupted if fail else resumed).append((stage, group, timeout))
                    if fail and stage == failing_stage and group[0] == ids[0]:
                        raise app.host.ModelTimeoutError("ChatGPT timed out")
                    if stage == "extract":
                        return dict(evidence=[], reasons=dict.fromkeys(group, "Out of scope"))
                    return dict(reviews={cid: dict(reason="Checked", reject={}, add=[], numbers={}) for cid in group})

                with self.assertRaisesRegex(app.BatchReviewError, "第 1 批.*ChatGPT timed out"):
                    extract_bundle(document, job, [], checkpoint, respond, report_label="Report",
                                   on_progress=lambda _stage, **detail: progress.append(detail))
                self.assertEqual([(group, timeout) for stage, group, timeout in interrupted if stage == failing_stage],
                                 [(ids[:20], None), (ids[:10], app.ATOM_TIMEOUT_RETRY_SECONDS),
                                  (ids[10:20], app.ATOM_TIMEOUT_RETRY_SECONDS), (ids[20:40], None), (ids[40:], None)])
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

        with patch.object(app.chatgpt, "codex_process", return_value=("codex", {})), patch.object(
            app.chatgpt.subprocess, "run", side_effect=TimeoutExpired("codex", 90)
        ) as run:
            with self.assertRaisesRegex(app.host.ModelTimeoutError, "90 秒"):
                app.chatgpt.generate("Return JSON.", {}, timeout=90)
        self.assertEqual(run.call_args.kwargs["timeout"], 90)

    def test_chatgpt_retrieval_expands_compact_atoms_before_validating(self):
        doc = app.ingest.parse_document(b"The unemployment rate was 4%.", "sources/001.txt")
        chunk, = doc["chunks"]
        job = {"parse_checksum": "compact-test"}
        state = dict(provider="chatgpt", phase="retrieve_queued",
                     ai_settings=dict(model_name="gpt-6-luna", reasoning_effort="max"))
        first = dict(reasons={"1": "Quantitative fact"}, evidence=[{
            "block": "1", "quote": chunk["text"], "claim": "The unemployment rate was 4%.",
            "subjects": ["unemployment"], "class": "水平数据", "why": "Observed level",
            "number": "n1", "details": [], "relation_anchors": [],
        }])
        revised = dict(first["evidence"][0], why="Observed source rate")
        del revised["number"]
        revised.update(value="4", unit="%", value_literal="4%")
        second = dict(reviews={"1": dict(reason="Checked against source", reject=[], add=[revised],
                                        numbers=[], unresolved=[])})
        with TemporaryDirectory() as scratch, patch.object(app.chatgpt, "local_mode", return_value=True), \
                patch.object(app.chatgpt, "check_login"), \
                patch.object(app.chatgpt, "generate", side_effect=[first, second]) as transport:
            generate = app.job_generator(state, None)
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
        doc = app.ingest.parse_document("阿联酋石油GDP增长4%。".encode(), "sources/001.txt")
        state = dict(provider="deepseek", phase="retrieve_queued", ai_settings=app.resolve_ai_settings("deepseek"))
        code = next(key for key, subtype in app.COMPACT_SUBTYPES.items() if subtype == "变化数据")
        first = dict(reasons={"1": "数据"}, evidence=[dict(block="1", quote="1.1",
            claim="阿联酋石油GDP增长4%。", subjects=["石油GDP"], number="n1",
            why="增速", details=[dict(field="geography", value="阿联酋")],
            relation_anchors=[], **{"class": code})])
        second = dict(reviews={"1": dict(reason="已核对", reject=[], add=[], numbers=[], unresolved=[])})
        with TemporaryDirectory() as scratch, patch.object(app.host, "model", side_effect=[first, second]) as transport:
            generate = app.job_generator(state, "test-key")
            self.assertTrue(app.uses_compact_atom_protocol(generate))
            bundle = extract_bundle(doc, {"parse_checksum": "deepseek-compact"}, [], Path(scratch),
                                    generate, report_label="Report", on_progress=Mock())
            self.assertEqual(transport.call_count, 2)
            for call in transport.call_args_list:
                self.assertEqual(call.kwargs["api_key"], "test-key")
                self.assertNotIn("output_schema", call.kwargs)
                self.assertIn("taxonomy", call.args[1])
            self.assertEqual(transport.call_args_list[1].args[1]["numbers"]["n1"]["kept_by"], ["e1"])
            self.assertFalse(app.uses_compact_atom_protocol(app.job_generator(dict(state, phase="evidence_review"), "test-key")))
        atom, = bundle["evidence"]
        self.assertEqual((atom["quote_start"], atom["value_literal"], atom["value"], atom["geography"]),
                         (0, "4%", "4", "阿联酋"))

    def test_compact_optional_event_time_and_empty_candidate(self):
        text = "2026年12月6日发布政策。"
        doc = app.ingest.parse_document(text.encode(), "sources/001.txt")
        state = dict(provider="deepseek", phase="retrieve_queued", ai_settings=app.resolve_ai_settings("deepseek"))
        code = next(key for key, subtype in app.COMPACT_SUBTYPES.items() if subtype == "行动")
        atom = dict(block="1", quote="1.1", claim=text, subjects=["政策"], number=None,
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
            return dict(reviews={"1": dict(reason="原文时间", reject=[], add=[corrected],
                                            numbers=[], unresolved=[])})
        with TemporaryDirectory() as scratch, patch.object(app.host, "model", side_effect=transport):
            bundle = extract_bundle(doc, {"parse_checksum": "event-time"}, [], Path(scratch),
                                    app.job_generator(state, "test-key"), report_label="Report", on_progress=Mock())
        self.assertEqual(len(calls), 2)
        accepted, = bundle["evidence"]
        self.assertEqual(accepted["event_time"], "2026年12月6日")
        self.assertEqual(accepted["summary"], text)

    def test_compact_unanchored_optional_date_is_not_published(self):
        doc = app.ingest.parse_document("6 December 2026: Policy announced.".encode(), "sources/001.txt")
        state = dict(provider="deepseek", phase="retrieve_queued", ai_settings=app.resolve_ai_settings("deepseek"))
        code = next(key for key, subtype in app.COMPACT_SUBTYPES.items() if subtype == "行动")
        atom = dict(block="1", quote="1.1", claim="Policy announced.", subjects=["policy"], number=None,
                    why="announcement", details=[dict(field="event_time", value="2026-12-06")],
                    relation_anchors=[], **{"class": code})
        first = dict(reasons={"1": "source claim"}, evidence=[atom])
        second = dict(reviews={"1": dict(reason="checked", reject=[], add=[atom], numbers=[], unresolved=[])})
        with TemporaryDirectory() as scratch, patch.object(app.host, "model", side_effect=[first, second]) as model:
            bundle = extract_bundle(doc, {"parse_checksum": "unknown-event-time"}, [], Path(scratch),
                                    app.job_generator(state, "test-key"), report_label="Report", on_progress=Mock())
        self.assertEqual(model.call_count, 2)
        accepted, = bundle["evidence"]
        self.assertNotIn("event_time", accepted)
        self.assertIn("6 December 2026", accepted["quote"])

    def test_compact_extract_keeps_valid_peers_on_invalid_atom(self):
        blocks = [dict(chunk_id=key, location=key, kind="paragraph", text=text)
                  for key, text in (("a", "甲增长4%。"), ("b", "乙增长6%。"))]
        payload = dict(target=blocks, adjacent=[], human_feedback=[], validation_feedback={})
        code = next(key for key, subtype in app.COMPACT_SUBTYPES.items() if subtype == "变化数据")
        valid = dict(block="1", quote="1.1", claim="甲增长4%。", subjects=["甲"], number="n1",
                     why="增速", details=[], relation_anchors=[], **{"class": code})
        invalid = dict(valid, block="2", quote="2.1", number="n99", claim="乙增长6%。", subjects=["乙"])
        with patch.object(app.host, "model", return_value=dict(reasons={"1": "数据", "2": "数据"},
                                                               evidence=[valid, invalid])):
            result = app.compact_atom_call(app.EXTRACT_PROMPT, payload, api_key="test-key",
                                           **app.resolve_ai_settings("deepseek"))
        self.assertEqual([row["chunk_id"] for row in result["evidence"]], ["a"])
        self.assertIn("unknown number ID", result["extraction_errors"]["b"])

    def test_compact_context_only_atom_does_not_discard_target_peers(self):
        target = dict(chunk_id="body", location="body/2", kind="paragraph", text="甲增长4%。")
        context = dict(chunk_id="heading", location="body/1", kind="paragraph", text="背景材料。")
        payload = dict(target=[target], adjacent=[target, context], human_feedback=[], validation_feedback={})
        code = next(key for key, subtype in app.COMPACT_SUBTYPES.items() if subtype == "变化数据")
        atom = dict(block="1", quote="1.1", claim="甲增长4%。", subjects=["甲"], number="n1",
                    why="增速", details=[], relation_anchors=["c1.1"], **{"class": code})
        extra = dict(atom, block="c1", quote="c1.1", number=None, claim="背景材料。", relation_anchors=[])
        def transport(_prompt, data, **_options):
            self.assertEqual(list(data["target"]), ["1"])
            self.assertEqual(list(data["context"]), ["c1"])
            return dict(reasons={"1": "数据"}, evidence=[atom, extra])
        with patch.object(app.host, "model", side_effect=transport):
            result = app.compact_atom_call(app.EXTRACT_PROMPT, payload, api_key="test-key",
                                           **app.resolve_ai_settings("deepseek"))
        self.assertEqual([row["chunk_id"] for row in result["evidence"]], ["body"])
        self.assertEqual(result["extraction_errors"], {})
        self.assertEqual(result["evidence"][0]["relation_anchors"][0]["chunk_id"], "heading")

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
            return dict(reviews={"1": dict(reason="已核对", reject=[], add=[], numbers=[], unresolved=[])})
        with patch.object(app.host, "model", side_effect=transport):
            result = app.compact_atom_call(app.REVIEW_PROMPT, payload, api_key="test-key",
                                           **app.resolve_ai_settings("deepseek"))
        self.assertIn("body", result["reviews"])

    def test_compact_recovers_missing_numeric_literal_only_when_unambiguous(self):
        code = next(key for key, subtype in app.COMPACT_SUBTYPES.items() if subtype == "水平数据")
        for text, value, unit, expected in (
            ("甲为4%。", "4", "%", "4%"),
            ("非石油PMI回升至55.3。", "55.3", "unknown", "55.3"),
            ("甲为4%，乙也为4%。", "4", "%", None),
        ):
            with self.subTest(text=text):
                target = dict(chunk_id="body", location="body/1", kind="paragraph", text=text)
                payload = dict(target=[target], adjacent=[], human_feedback=[], validation_feedback={})
                atom = dict(block="1", quote="1.1", claim=text, subjects=["指标"], number=None,
                            why="原文水平", details=[dict(field="value", value=value), dict(field="unit", value=unit)],
                            relation_anchors=[], **{"class": code})
                with patch.object(app.host, "model", return_value=dict(reasons={"1": "数据"}, evidence=[atom])):
                    result = app.compact_atom_call(app.EXTRACT_PROMPT, payload, api_key="test-key",
                                                   **app.resolve_ai_settings("deepseek"))
                if expected is None:
                    self.assertFalse(result["evidence"])
                    self.assertIn("ambiguous numeric occurrence", result["extraction_errors"]["body"])
                else:
                    actual, = result["evidence"]
                    self.assertEqual(actual["value_literal"], expected)
                    self.assertEqual(actual["value_start"], text.index(expected))

    def test_plain_visual_table_header_supplies_exact_unit(self):
        location = "word/document.xml/image 1/word/media/image.png"
        header_text = "行业 | 实际增加值（亿迪拉姆） | GDP占比\n"
        row_text = "建筑业 | 332 | —"
        header = dict(chunk_id="header", kind="visual_transcription", text=header_text,
                      location=f"{location}/chars 1-{len(header_text)}")
        row = dict(chunk_id="row", kind="visual_transcription", text=row_text,
                   location=f"{location}/chars {len(header_text)+1}-{len(header_text)+len(row_text)}")
        unit, anchor = app.validate.visual_column_unit(row, row_text.index("332"),
                                                      row_text.index("332")+3, {"header": header, "row": row})
        self.assertEqual(unit, "亿迪拉姆")
        self.assertEqual(header_text[anchor["quote_start"]:anchor["quote_start"]+len(unit)], unit)
        other = dict(header, location=location.replace("image 1", "image 2"))
        self.assertIsNone(app.validate.visual_column_unit(row, row_text.index("332"),
                                                         row_text.index("332")+3, {"header": other, "row": row}))

    def test_compact_numeric_atom_can_use_exact_sentence_from_selected_occurrence(self):
        text = "甲减少4%。乙达到4%。"
        doc = app.ingest.parse_document(text.encode(), "sources/001.txt")
        chunk, = doc["chunks"]
        state = dict(provider="chatgpt", phase="retrieve_queued", ai_settings=app.resolve_ai_settings("chatgpt"))
        atom = dict(block="1", quote="", claim="乙达到4%。", subjects=["乙"], number="n2",
                    why="原文水平", details=[], relation_anchors=[], **{"class": "水平数据"})

        def transport(_instructions, payload, **_options):
            if "first" not in payload:
                return dict(reasons={"1": "两个主体的数据"}, evidence=[atom])
            self.assertEqual(payload["numbers"]["n2"]["kept_by"], ["e1"])
            self.assertNotIn("kept_by", payload["numbers"]["n1"])
            review = _options["output_schema"]["properties"]["reviews"]["properties"]["1"]["properties"]
            self.assertEqual(review["reject"]["items"]["properties"]["id"]["enum"], ["e1"])
            self.assertEqual(review["numbers"]["items"]["properties"]["id"]["enum"], ["n1", "n2"])
            other = dict(atom, number="n1", claim="甲减少4%。", subjects=["甲"])
            return dict(reviews={"1": dict(reason="已复核", reject=[], add=[other], numbers=[], unresolved=[])})

        with TemporaryDirectory() as scratch, patch.object(app.chatgpt, "local_mode", return_value=True), \
                patch.object(app.chatgpt, "check_login"), patch.object(app.chatgpt, "generate", side_effect=transport):
            bundle = extract_bundle(doc, {"parse_checksum": "quote-by-number"}, [], Path(scratch),
                                    app.job_generator(state, None), report_label="Report", on_progress=Mock())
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
        atom = dict(block="1", quote="1.2", claim="乙达到4%。", subjects=["乙"], number="n2",
                    why="原文水平", details=[], relation_anchors=["c1.1"],
                    **{"class": next(key for key, subtype in app.COMPACT_SUBTYPES.items() if subtype == "水平数据")})

        def transport(_instructions, data, *, output_schema, **_options):
            self.assertEqual(data["target"]["1"]["excerpts"], {"1.1": "甲减少4%。", "1.2": "乙达到4%。"})
            self.assertEqual(data["numbers"]["n2"]["excerpt"], "1.2")
            schema = output_schema["properties"]["evidence"]["items"]["properties"]
            self.assertEqual(schema["quote"]["enum"], ["1.1", "1.2"])
            self.assertEqual(schema["relation_anchors"]["items"]["enum"], ["1.1", "1.2", "c1.1"])
            self.assertEqual(list(data["context"]), ["c1"])
            return dict(reasons={"1": "两项指标"}, evidence=[atom])

        with patch.object(app.chatgpt, "generate", side_effect=transport):
            result = app.compact_atom_call(app.EXTRACT_PROMPT, payload, **app.resolve_ai_settings("chatgpt"))
        actual, = result["evidence"]
        self.assertEqual(actual["quote"], "乙达到4%。")
        self.assertEqual(actual["quote_start"], text.index("乙"))
        self.assertEqual(actual["value_start"], text.rindex("4%"))
        self.assertEqual(actual["relation_anchors"], [dict(chunk_id="heading", quote="行业数据", quote_start=0)])
        chart = "| 项目 | 3.2%；初值 |"
        self.assertEqual(list(app.source_excerpts(chart, "visual_transcription")), [(0, chart)])

    def test_compact_review_restricts_choices_per_block_and_keeps_valid_peer(self):
        chunks = [dict(chunk_id=key, location=key, kind="paragraph", text=key) for key in ("a", "b")]
        payload = dict(chunks=chunks, adjacent=[], human_feedback=[], validation_feedback={},
                       first=[dict(id="original-a", chunk_id="a", quote="a")],
                       numeric_tokens={"1": dict(chunk_id="a", start=0, token="4%"),
                                       "2": dict(chunk_id="b", start=0, token="6%")})

        def transport(_instructions, _payload, *, output_schema, **_options):
            rows = output_schema["properties"]["reviews"]["properties"]
            first, second = (rows[key]["properties"] for key in ("1", "2"))
            self.assertEqual(first["reject"]["items"]["properties"]["id"]["enum"], ["e1"])
            self.assertEqual(second["reject"]["maxItems"], 0)
            self.assertEqual(second["add"]["items"]["properties"]["block"]["enum"], ["2"])
            self.assertEqual(second["numbers"]["items"]["properties"]["id"]["enum"], ["n2"])
            valid = dict(reason="Checked", add=[], reject=[], numbers=[
                dict(id="n1", decision="metadata", reason="Local label"),
                dict(id="n2", decision="context_only", reason="Foreign label"),
                dict(id="n99", decision="metadata", reason="Unknown ID")], unresolved=[])
            invalid = dict(valid, reject=[dict(id="unlisted", reason="Invalid ID")])
            return {"reviews": {"1": valid, "2": invalid}}

        with patch.object(app.chatgpt, "generate", side_effect=transport):
            result = app.compact_atom_call(app.REVIEW_PROMPT, payload, **app.resolve_ai_settings("chatgpt"))
        self.assertEqual(list(result["reviews"]), ["a"])
        self.assertEqual(result["reviews"]["a"]["numbers"],
                         {"1": dict(decision="metadata", reason="Local label")})
        self.assertIn("unlisted", result["review_errors"]["b"])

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
                doc = app.ingest.parse_document(passage.encode(), "sources/report.txt")
                chunk, = doc["chunks"]
                cid = chunk["chunk_id"]
                raw = dict(chunk_id=cid, quote=passage, summary=passage, subjects=["指标"],
                           information_subtype="水平数据", information_type="事实数据", classification_reason="原文数值",
                           reference_period="unknown", value=value, unit=unit, value_literal=literal)
                original = {cid: chunk}
                if anchor:
                    raw["relation_anchors"] = [dict(chunk_id=cid, quote=anchor)]
                atom, = app.attach_candidates([raw], doc, original, "Report").values()
                self.assertEqual(atom["unit"], expected)
                self.assertEqual([row["quote"] for row in atom["relation_anchors"]], [anchor] if anchor else [])
                self.assertEqual(app.validate.atom_issues(doc, atom, chunk, original), [])
                if expected == "unknown":
                    self.assertTrue(app.validate.atom_issues(doc, dict(atom, unit="美元"), chunk, original))
                if "—" in literal:
                    self.assertEqual([item[2] for item in app.validate.numeric_spans(chunk)], [literal])
                    partial = dict(atom, value_literal="1.7%", value="1.7")
                    self.assertTrue(app.validate.atom_issues(doc, partial, chunk, original))

    def test_unit_without_value_is_normalized_without_hiding_numeric_anchor_errors(self):
        text = "产量小幅增长。另有4%的增幅。"
        doc = app.ingest.parse_document(text.encode(), "sources/report.txt")
        chunk, = doc["chunks"]
        cid = chunk["chunk_id"]
        raw = dict(chunk_id=cid, quote="产量小幅增长。", summary="产量小幅增长。",
                   subjects=["产量"], information_type=app.ATOM_PRIMARY_TYPES["客观状态"], information_subtype="客观状态",
                   classification_reason="原文定性描述", unit="%")
        visible = {cid: chunk}
        atom, = app.attach_candidates([raw], doc, visible, "Report").values()
        self.assertIsNone(atom["value"])
        self.assertIsNone(atom["unit"])
        self.assertEqual(app.validate.atom_issues(doc, atom, chunk, visible), [])
        # A numeric anchor with no value must still fail the unchanged validator.
        invalid = dict(raw, quote="另有4%的增幅。", summary="另有4%的增幅。", value_literal="4%")
        atom, = app.attach_candidates([invalid], doc, visible, "Report").values()
        self.assertIn("invalid qualitative value anchor", app.validate.atom_issues(doc, atom, chunk, visible))

    def test_bare_index_unit_is_not_invented_but_explicit_unit_is_preserved(self):
        for text, literal, unit, expected in (
            ("8月非石油PMI回升至55.3。", "55.3", "点", "unknown"),
            ("指数升至112.4。", "112.4", "指数点", "unknown"),
            ("PMI回升至55.3点。", "55.3点", "点", "点"),
            ("石油产量为55.3。", "55.3", "点", "点"),
        ):
            with self.subTest(text=text):
                doc = app.ingest.parse_document(text.encode(), "sources/report.txt")
                chunk, = doc["chunks"]
                cid = chunk["chunk_id"]
                raw = dict(chunk_id=cid, quote=text, summary=text, subjects=["指标"],
                           information_subtype="水平数据", information_type="事实数据", classification_reason="原文数值",
                           reference_period="unknown", value="112.4" if "112.4" in text else "55.3",
                           unit=unit, value_literal=literal)
                atom, = app.attach_candidates([raw], doc, {cid: chunk}, "Report").values()
                self.assertEqual(atom["unit"], expected)
                issues = app.validate.atom_issues(doc, atom, chunk, {cid: chunk})
                if "石油产量" in text:
                    self.assertIn("unit not supported by literal/quoted unit context", issues)
                else:
                    self.assertEqual(issues, [])

    def test_compact_word_visuals_preserve_original_rows_and_same_column_units(self):
        root = Path(__file__).resolve().parents[1]
        source = next((root / "project" / "sources").glob("*.docx"))
        key = f"sources/{source.name}"
        adapter = json.loads((root / "tests" / "fixtures" / "word-visuals.json").read_text(encoding="utf-8"))[key]
        raw = source.read_bytes()
        original = app.ingest.parse_document(raw, key, adapter)
        compact = app.ingest.parse_document(raw, key, adapter, compact_visuals=True)
        self.assertEqual(original["source_hash"], compact["source_hash"])
        self.assertEqual(compact["parse_version"], "docx-5")
        app.validate.validate_parse(compact)

        def figures(document):
            grouped = {}
            for chunk in document["chunks"]:
                if chunk["kind"] == "visual_transcription":
                    location = app.common.visual_location(chunk["location"])
                    grouped[location] = grouped.get(location, "") + chunk["text"]
            return grouped

        self.assertEqual(figures(original), figures(compact))
        old_counts = [len(app.validate.numeric_spans(row)) for row in original["chunks"]
                      if row["kind"] == "visual_transcription"]
        compact_counts = [len(app.validate.numeric_spans(row)) for row in compact["chunks"]
                          if row["kind"] == "visual_transcription"]
        self.assertGreater(max(old_counts), 18)
        self.assertLessEqual(max(compact_counts), 18)

        location = "word/document.xml/image 1/word/media/image.png"
        header_text = "| 年份 | 实际增加值（亿迪拉姆） | 备注 |\n| --- | --- | --- |\n"
        row_text = "| 2026 | 4730 | 12 |"
        header = dict(chunk_id="header", kind="visual_transcription", text=header_text,
                      location=f"{location}/chars 1-{len(header_text)}")
        data = dict(chunk_id="data", kind="visual_transcription", text=row_text,
                    location=f"{location}/chars {len(header_text)+1}-{len(header_text)+len(row_text)}")
        visible = {"header": header, "data": data}
        unit, anchor = app.validate.visual_column_unit(data, row_text.index("4730"),
                                                      row_text.index("4730") + 4, visible)
        self.assertEqual(unit, "亿迪拉姆")
        self.assertEqual(header_text[anchor["quote_start"]:][:len(unit)], unit)
        self.assertIsNone(app.validate.visual_column_unit(data, row_text.index("12"),
                                                         row_text.index("12") + 2, visible))
        repeated_text = "| 率 | 12 | 12 |"
        repeated = dict(data, text=repeated_text)
        visible = {"data": repeated}
        document = dict(source="sources/report.docx", source_hash="fixture", chunks=[repeated])
        last_cell = repeated_text.rindex("12")
        raw = dict(chunk_id="data", quote="12", summary="该期数值为12", subjects=["指标"],
                   information_subtype="水平数据", information_type="事实数据", classification_reason="原图数值",
                   reference_period="unknown", value="12", value_literal="12", value_start=last_cell)
        atom, = app.attach_candidates([raw], document, visible, "Report").values()
        self.assertEqual((atom["quote_start"], atom["value_start"], atom["unit"]),
                         (last_cell, last_cell, "unknown"))
        self.assertEqual(app.validate.atom_issues(document, atom, repeated, visible), [])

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
                atom, = app.attach_candidates([raw], doc, {"chart": chunk}, "Report").values()
                self.assertEqual(atom["unit"], expected)
                self.assertEqual(app.validate.atom_issues(doc, atom, chunk, {"chart": chunk}), [])
                self.assertIn("missing subject labels",
                              app.validate.atom_issues(doc, dict(atom, subjects=[]), chunk, {"chart": chunk}))

    def test_compact_numeric_repair_keeps_reviewed_evidence_and_requests_only_missing_number(self):
        doc = app.ingest.parse_document(b"A was 4% and B was 6%.", "sources/001.txt")
        job = {"parse_checksum": "numeric-repair-test"}
        state = dict(provider="chatgpt", phase="retrieve_queued", ai_settings=app.resolve_ai_settings("chatgpt"))
        atoms = [dict(block="1", quote=f"{subject} was {rate}%", claim=f"{subject} was {rate}%.",
                      subjects=[subject], number=f"n{index}", why="Observed rate", **{"class": "水平数据"})
                 for index, (subject, rate) in enumerate((("A", 4), ("B", 6)), 1)]

        def transport(_prompt, payload, **_options):
            if "first" not in payload:
                return {"reasons": {"1": "Two rates"}, "evidence": atoms}
            if "numeric_only" not in payload:
                old = next(row for row in payload["first"] if row["value"] == "6")
                self.assertEqual(payload["numbers"]["n2"]["kept_by"], [old["id"]])
                return {"reviews": {"1": dict(reason="B needs revision", reject={old["id"]: "Revise B"},
                                               add=[], numbers={})}}
            self.assertEqual(payload["numeric_only"], ["1"])
            self.assertEqual(payload["first"], [])
            self.assertEqual(list(payload["numbers"]), ["n1"])
            corrected = dict(atoms[1], number="n1", claim="B's reported rate was 6%.")
            return {"reviews": {"1": dict(reason="Restored reported B rate", reject={}, add=[corrected], numbers={})}}

        with TemporaryDirectory() as scratch, patch.object(app.chatgpt, "local_mode", return_value=True), \
                patch.object(app.chatgpt, "check_login"), \
                patch.object(app.chatgpt, "generate", side_effect=transport) as model:
            bundle = extract_bundle(doc, job, [], Path(scratch), app.job_generator(state, None),
                                    report_label="Report", on_progress=Mock())
        self.assertEqual(model.call_count, 3)
        self.assertEqual({atom["summary"] for atom in bundle["evidence"]},
                         {"A was 4%.", "B's reported rate was 6%."})

    def test_numeric_repair_preserves_corrected_same_id_and_receipts(self):
        doc = app.ingest.parse_document(b"A was 4%, B was 6%, C was 8%.", "sources/001.txt")
        state = dict(provider="deepseek", phase="retrieve_queued", ai_settings=app.resolve_ai_settings("deepseek"))
        code = next(key for key, subtype in app.COMPACT_SUBTYPES.items() if subtype == "水平数据")
        atoms = [dict(block="1", quote="1.1", claim=f"{subject} was {rate}%.", subjects=[subject],
                      number=f"n{index}", why="Observed rate", details=[], relation_anchors=[], **{"class": code})
                 for index, (subject, rate) in enumerate((("A", 4), ("B", 6), ("C", 8)), 1)]
        review_calls = []
        def transport(_prompt, payload, **_options):
            if "first" not in payload:
                return dict(reasons={"1": "Three rates"}, evidence=atoms)
            review_calls.append(payload)
            if "numeric_only" not in payload:
                b, c = (next(row for row in payload["first"] if row["value"] == value) for value in ("6", "8"))
                return dict(reviews={"1": dict(reason="Revise B and C",
                            reject=[dict(id=b["id"], reason="Refine B"), dict(id=c["id"], reason="Refine C")],
                            add=[dict(atoms[1], why="Corrected B")], numbers=[], unresolved=[])})
            self.assertEqual(list(payload["numbers"]), ["n1"])
            self.assertEqual(payload["numbers"]["n1"]["token"], "8%")
            self.assertNotIn("kept_by", payload["numbers"]["n1"])
            self.assertNotIn("1", payload.get("fix", {}))
            return dict(reviews={"1": dict(reason="Restore C", reject=[],
                         add=[dict(atoms[1], number="n2", why="Unrequested revision"),
                              dict(atoms[0], number=None, why="Unrequested claim"),
                              dict(atoms[1], number=None, why="Unrequested numeric revision",
                                   details=[dict(field="value", value="6"), dict(field="unit", value="%")]),
                              dict(atoms[2], number=None, why="Corrected C",
                                   details=[dict(field="value", value="8"), dict(field="unit", value="%")])],
                         numbers=[], unresolved=[])})
        with TemporaryDirectory() as scratch, patch.object(app.host, "model", side_effect=transport):
            bundle = extract_bundle(doc, {"parse_checksum": "same-id-repair"}, [], Path(scratch),
                                    app.job_generator(state, "test-key"), report_label="Report", on_progress=Mock())
        self.assertEqual(len(review_calls), 2)
        by_value = {row["value"]: row for row in bundle["evidence"]}
        self.assertEqual(set(by_value), {"4", "6", "8"})
        self.assertEqual(by_value["6"]["classification_reason"], "Corrected B")
        self.assertEqual(by_value["8"]["classification_reason"], "Corrected C")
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
        with patch.object(app.chatgpt, "codex_process", return_value=("codex", {})), patch.object(
            app.chatgpt.subprocess, "run", side_effect=run
        ):
            self.assertEqual(app.chatgpt.generate("Return JSON.", {}, output_schema=schema), {"answer": "ok"})

    def test_compact_review_cannot_discard_every_anchored_figure_as_context(self):
        doc = app.ingest.parse_document(b"A was 4% and B was 6%.", "sources/001.txt")
        job = {"parse_checksum": "compact-numbers-test"}
        state = dict(provider="chatgpt", phase="retrieve_queued", ai_settings=app.resolve_ai_settings("chatgpt"))
        def transport(_prompt, payload, **_options):
            if "first" not in payload:
                return dict(reasons={"1": "Two reported rates"}, evidence=[{
                    "block": 1, "quote": f"{subject} was {number}%", "claim": f"{subject} was {number}%.",
                    "subjects": [subject], "class": "水平数据", "why": "Observed rate",
                    "value": number, "unit": "%", "value_literal": f"{number}%",
                } for subject, number in (("A", 4), ("B", 6))])
            return dict(reviews={"1": dict(reason="Discard the rates", add=[],
                reject={row["id"]: "Context only" for row in payload["first"]},
                numbers={key: ["context_only", "Context only"] for key in payload.get("numbers", {})})})
        with TemporaryDirectory() as scratch, patch.object(app.chatgpt, "local_mode", return_value=True), \
                patch.object(app.chatgpt, "check_login"), patch.object(app.chatgpt, "generate", side_effect=transport):
            with self.assertRaisesRegex(app.BatchReviewError, "移除了本块所有已定位的数值证据"):
                extract_bundle(doc, job, [], Path(scratch), app.job_generator(state, None),
                               report_label="Report", on_progress=Mock())

    def test_first_pass_validation_is_supplied_before_review(self):
        document = app.ingest.parse_document(b"Sales reached 4%.", "sources/001.txt")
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
        document = app.ingest.parse_document(b"\n".join([b"Publication credits"] * 45), "sources/001.txt")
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
                patch.object(app, "ATOM_OUTPUT_TOKENS", 20 * app.atom_output_estimate({"text": "Publication credits"}, 0)):
            checkpoint = Path(scratch) / "checkpoints"
            records = app.atom_checkpoint(checkpoint, job, [], generate, "Report")
            with self.assertRaises(app.BatchReviewError):
                extract_bundle(document, job, [], checkpoint, generate, report_label="Report", on_progress=Mock())
            self.assertEqual(reviewed, {r["chunk_id"] for r in chunks[20:]})
            self.assertEqual(len(app.common.load_record(records / "20.json")["accepted"]), 20)
            self.assertEqual(len(app.common.load_record(records / "40.json")["accepted"]), 5)

    def test_long_request_flushes_actual_progress(self):
        from time import sleep
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder=app.create("alice","Progress",[("source.txt",b"Report")],False)
            state=app.read_project(folder)
            state.update(retrieve_run="progress", feedback=[], correct=[])
            observed=[]
            def model(prompt,payload):
                if "extraction pass" in prompt:
                    sleep(.6)
                    current=app.read_project(folder)["progress"]["documents"]["sources/001.txt"]
                    observed.append(current["active_batches"][0]["stage"])
                    return {"evidence":[],"reasons":{row["chunk_id"]:"Title" for row in payload["target"]}}
                return {"reviews":{row["chunk_id"]:{"reason":"Checked","reject":{},"add":[],"numbers":{}} for row in payload["chunks"]}}
            app.retrieve_job(folder,state,model)
            self.assertEqual(observed,["first_pass"])
            document = app.read_project(folder)["progress"]["documents"]["sources/001.txt"]
            self.assertEqual(document["stage"], "done")
            self.assertEqual(document["verified_batches"], [1])
            self.assertEqual(document["batch_ranges"], [{"batch": 1, "block_start": 1, "block_end": 1}])

    def test_retrieval_progress_shows_each_source_and_current_review_step(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit"):
            folder = app.create("local-dev", "Progress", [("first.txt", b"First report"), ("second.txt", b"Second report")],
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
                "active_batches": [old_batch, dict(old_batch, stage="validate_batch", batch=3,
                                                  block_start=17, block_end=20, missing=0)],
            }
            app.save(folder / "state.json", state)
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
            app.save(folder / "state.json", state)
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
        ), patch.object(app.BackgroundWorker, "submit"):
            folder = app.create("local-dev", "Progress", [("report.txt", b"Report")], False, provider="chatgpt")
            state = app.read_project(folder)
            document = dict(stage="batches", blocks=6, batches=3, completed_batches=1,
                            batch_ranges=[dict(batch=n, block_start=2*n-1, block_end=2*n) for n in (1, 2, 3)],
                            verified_batches=[2], failed_batches=[],
                            active_batches=[dict(batch=1, stage="second_missing", missing=1, attempt=2)])
            state.update(phase="retrieve_queued", progress=dict(stage="scan", done=0, total=1,
                         documents={"sources/001.txt": document}))
            path = folder / "state.json"
            app.save(path, state)
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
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
            app.save(path, state)
            ui.run()
            self.assertEqual(batch_rows()[0][2], "原文复查超时，分段补跑 · 2 个原文块，正在处理第 2 / 2 组")

            state["progress"].update(stage="finish", done=1)
            document.update(stage="done", completed_batches=3, verified_batches=[1, 2, 3], active_batches=[])
            app.save(path, state)
            ui.run()
            self.assertIn("正在验收证据并生成报告", [row.value for row in ui.info])
            self.assertEqual([row[2] for row in batch_rows()], ["已校验"] * 3)

            state.update(phase="blocked", retry="retrieve_queued", error="模拟连接中断")
            state["progress"].update(stage="scan", done=0)
            document.update(stage="batches", completed_batches=1, verified_batches=[2], failed_batches=[1])
            app.save(path, state)
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(any("模拟连接中断" in row.value for row in ui.warning))
            self.assertIn("开始提取", [button.label for button in ui.button])
            self.assertIn("返回新建项目", [button.label for button in ui.button])
            self.assertEqual([row[2] for row in batch_rows()], ["提取未通过", "已校验", "待继续"])

    def test_document_extraction_precedes_research_selection_and_synthesis(self):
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
            self.assertIn("#### 信息提取", [heading.value for heading in ui.markdown])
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

            self.assertNotIn("研究主题", [field.label for field in ui.text_input])
            self.assertFalse(button("开始提取").proto.disabled)
            button("开始提取").click().run()
            notice = pending_notice()
            self.assertTrue(notice.proto.expanded)
            self.assertEqual([element.proto.body for element in notice.get("html")],
                             ["<strong>report.txt</strong>", "<strong>notes.txt</strong>"])
            self.assertIn("标题 · Annual report", notice.text[0].value)
            self.assertIn("作者 / 机构 · 暂无记录", notice.text[0].value)
            self.assertIn("标题 · 暂无记录", notice.text[1].value)
            self.assertEqual(app.read_project(folder), state)
            submit.assert_not_called()

            metadata_tab = ui
            next(widget for widget in metadata_tab.button if widget.label == "确认资料信息").click().run()
            self.assertTrue(app.read_project(folder)["books"]["sources/001.txt"]["confirmed"])
            self.assertEqual(ui.radio(key=f"bibliography-source-{folder.name}").options,
                             ["report.txt · 已确认", "notes.txt · 资料信息待确认"])
            self.assertEqual([element.proto.body for element in pending_notice().get("html")],
                             ["<strong>notes.txt</strong>"])
            ui.radio(key=f"bibliography-source-{folder.name}").set_value("sources/002.txt").run()
            metadata_tab = ui
            next(widget for widget in metadata_tab.button if widget.label == "确认资料信息").click().run()
            self.assertTrue(app.read_project(folder)["books"]["sources/002.txt"]["confirmed"])
            self.assertIsNone(pending_notice())
            button("开始提取").click().run()
            self.assertFalse(ui.exception)
            queued = app.read_project(folder)
            self.assertEqual(queued["phase"], "retrieve_queued")
            self.assertNotIn("task", queued)
            self.assertNotIn("scope", queued)
            self.assertNotIn("extraction_mode", queued)
            submit.assert_called_with(folder, "test-key", queued["revision"])
            retrieval_submissions = submit.call_count

            def model(system, payload, *, api_key, **settings):
                if "first" not in payload:
                    code = next(key for key, subtype in app.COMPACT_SUBTYPES.items() if subtype == "客观状态")
                    return {"evidence": [dict(block=block, quote=excerpt, claim="Annual report",
                                              subjects=["report"], number=None, why="Describes the report",
                                              details=[], relation_anchors=[], **{"class": code})
                                         for block, row in payload["target"].items()
                                         for excerpt, text in row["excerpts"].items() if text == "Annual report"],
                            "reasons": {block: "Reviewed" for block in payload["target"]}}
                return {"reviews": {block: dict(reason="Checked against the source", reject=[], add=[],
                                                numbers=[], unresolved=[])
                                    for block in payload["target"]}}

            with patch.object(app.host, "model", side_effect=model):
                app.work_once(folder, "test-key", queued["revision"])
            import streamlit
            from io import BytesIO
            from zipfile import ZipFile
            with patch.object(streamlit, "download_button", wraps=streamlit.download_button) as download:
                ui.run()
                args, options = download.call_args
                self.assertEqual(args[0], "下载结果")
                self.assertEqual(options["type"], "primary")
                self.assertEqual(options["mime"], "application/zip")
                with ZipFile(BytesIO(args[1]())) as archive:
                    self.assertEqual(set(archive.namelist()), {"evidence.jsonl", "audit.json", "report.html"})
                    for filename in archive.namelist():
                        self.assertEqual(archive.read(filename),
                                         (folder / "output" / queued["retrieve_run"] / filename).read_bytes())
            setup = app.read_project(folder)
            self.assertEqual(setup["phase"], "evidence_review")
            self.assertFalse(ui.exception)
            self.assertNotIn("原子信息清单", [heading.value for heading in ui.subheader])
            self.assertFalse(any("来源未独立核查" in caption.value for caption in ui.caption))
            self.assertFalse(any("证据详情" in heading.value for heading in ui.markdown))
            self.assertNotIn("提出证据修订", [panel.label for panel in ui.expander])
            self.assertEqual(ui.text_input(key=f"catalog-{queued['retrieve_run']}-query").label, "搜索信息")
            self.assertEqual([widget.label for widget in ui.main.button][-2:],
                             ["进入信息综合", "返回新建项目"])
            self.assertEqual(ui.button(key=f"catalog-{queued['retrieve_run']}-next").proto.type, "primary")
            self.assertEqual(ui.dataframe[0].value["信息点"].tolist(), ["Annual report"])
            self.assertNotIn("原文位置", ui.dataframe[0].value.columns)
            self.assertNotIn("查看原文", [field.label for field in ui.selectbox])
            self.assertIn("匹配 1 / 1 条", [caption.value for caption in ui.caption])
            ui.text_input(key=f"catalog-{queued['retrieve_run']}-query").set_value("no-match").run()
            self.assertFalse(ui.exception)
            self.assertTrue(any("没有符合筛选条件" in item.value for item in ui.info))
            ui.button(key=f"catalog-{queued['retrieve_run']}-reset").click().run()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.dataframe[0].value["信息点"].tolist(), ["Annual report"])
            self.assertTrue((folder / "output" / queued["retrieve_run"] / "evidence.jsonl").exists())
            self.assertNotIn("确认证据并设置综合任务", [widget.label for widget in ui.button])
            self.assertNotIn("task", setup)
            self.assertEqual(submit.call_count, retrieval_submissions)
            ui.button(key=f"catalog-{queued['retrieve_run']}-next").click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(any(field.label == "搜索信息" for field in ui.text_input))
            synthesis_tab = next(tab for tab in ui.tabs if tab.label == "信息综合")
            language = next(field for field in synthesis_tab.selectbox if field.label == "输出语言")
            methods = next(field for field in synthesis_tab.multiselect if field.label == "综合方法")
            self.assertEqual(language.value, "zh-CN")
            self.assertEqual(methods.value, ["thematic"])

            button("开始综合").click().run()
            self.assertIn("请填写研究问题与纳入范围。", [error.value for error in ui.error])
            input_with_label("研究问题与纳入范围").set_value("比较报告中的行业数据")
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
            self.assertNotEqual(synthesis["retrieve_run"], queued["retrieve_run"])
            self.assertEqual(synthesis["synthesis_selection"]["catalog_run"], queued["retrieve_run"])
            self.assertEqual(synthesis["synthesis_selection"]["objective"], "比较报告中的行业数据")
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
            sections = ("<h3>信息提取</h3>", "<h3>信息综合</h3>", "<h3>情报分析</h3>",
                        "中国驻阿联酋大使馆经商处 | 国家发展改革委国家信息中心", '<img class="welcome-art"')
            self.assertEqual(sorted(sections, key=welcome.index), list(sections))
            self.assertNotIn("主要功能", welcome)
            self.assertNotIn("开发者信息：", welcome)
            self.assertEqual([button.key for button in ui.button],
                             ["nav-home", "nav-new", "nav-shared-library", "nav-shared-search", "nav-shared-intake", "nav-shared-projects"])
            self.assertFalse(ui.sidebar.selectbox)
            self.assertFalse(ui.sidebar.text_input)
            ui.button(key="nav-home").click().run()
            self.assertEqual([heading.value for heading in ui.title], ["工作台"])
            ui.button(key=folder.name).click().run()
            self.assertFalse(ui.exception)
            self.assertEqual([tab.label for tab in ui.tabs],
                             ["信息提取", "信息综合", "情报分析"])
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
            self.assertIn("信息核对 1 份资料信息待确认 · 1 张图片待核对", statuses)
            self.assertIn("正在提取并校验证据 已验收 1 / 3 份资料", statuses)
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
            self.assertIn("出版信息线索预览；正式全文解析在信息提取阶段执行。", [caption.value for caption in ui.caption])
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
            other = io.BytesIO()
            Image.new("RGB", (2, 2), "black").save(other, format="PNG")
            archive.writestr("word/media/second.png", other.getvalue())

        return raw_document.getvalue()

    def test_deepseek_manual_image_review_saves_text_and_skips_blank(self):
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
            self.assertFalse(ui.exception)
            self.assertFalse(ui.warning)
            saved = app.read(state_path)["adapters"]["sources/001.docx"]["images"]
            self.assertEqual([entry["status"] for entry in saved], ["transcribed", "no_research_text"])
            self.assertEqual(saved[0]["text"], "Industry | GDP growth\nRetail | 6%")
            self.assertNotIn("text", saved[1])
            self.assertIn("图片已全部核对", [caption.value for caption in ui.caption])

    def test_deepseek_start_extraction_skips_untranscribed_images(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(app.BackgroundWorker, "submit") as submit:
            folder = app.create("local-dev", "默认跳过图片", [("report.docx", self.image_document())],
                                False, api_key="test-key", credential_secret=CREDENTIAL_SECRET)
            state = app.read_project(folder)
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            source = state["sources"][0]["source"]
            state["books"][source]["confirmed"] = True
            app.save(folder / "state.json", state)
            ui = AppTest.from_file(str(app.ROOT / "streamlit_app.py"))
            ui.session_state["route"] = folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(any("开始提取时默认跳过" in item.value for item in ui.caption))
            next(button for button in ui.button if button.label == "开始提取").click().run()
            self.assertFalse(ui.exception)
            saved = app.read_project(folder)
            self.assertEqual(saved["phase"], "retrieve_queued")
            adapter = saved["adapters"][source]
            self.assertEqual([entry["status"] for entry in adapter["images"]], ["no_research_text"] * 2)
            self.assertTrue(all("DeepSeek 未识别" in entry["review_note"] for entry in adapter["images"]))
            self.assertEqual(app.extraction_readiness(saved), ([], {}))
            submit.assert_called()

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

        with patch.object(app.chatgpt, "codex_process", return_value=("codex", {})), patch.object(
            app.chatgpt.subprocess, "run", side_effect=run
        ):
            self.assertEqual(app.chatgpt.transcribe_image(raw), expected)
            self.assertEqual(app.chatgpt.transcribe_image(raw, model_name="gpt-6.1-terra",
                                                         reasoning_effort="high"), expected)
        self.assertEqual(requests, [("gpt-6-luna", 'model_reasoning_effort="medium"'),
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
            with patch.object(app.chatgpt, "generate", return_value={"fields": {}}), patch.object(app.chatgpt, "check_login") as login, patch.object(
                app.chatgpt, "transcribe_image", side_effect=lambda raw, **_: {app.common.digest(image): text for (_, image), text in zip(app.ingest.images(self.image_document()), (first, second), strict=True)}[app.common.digest(raw)]
            ) as transcribe:
                app.work_once(folder, None)
                self.assertEqual(transcribe.call_count, 2)
                login.assert_called_once()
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

    def test_duplicate_upload_rejected_without_mutating_project(self):
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ):
            original = self.image_document()
            with self.assertRaisesRegex(ValueError, "内容完全相同"):
                app.create("alice", "重复资料", [("report.docx", original), ("copy.docx", original)], False)
            folder = app.create("alice", "图表核对", [("report.docx", original)], False)
            state = app.read_project(folder)
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            app.save(folder / "state.json", state)
            before = app.read_project(folder)
            with self.assertRaisesRegex(ValueError, "内容完全相同"):
                app.append_sources(folder, before["revision"], [("copy.docx", original)])
            self.assertEqual(app.read_project(folder), before)
            self.assertFalse((folder / ".pending-sources").exists())
            app.append_sources(folder, before["revision"], [("report.txt", b"Different text")])
            self.assertEqual(len(app.read_project(folder)["sources"]), 2)

    def test_confirmed_visual_adapter_defers_parser_cache_until_retrieval(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            original = self.image_document()
            folder = app.create("alice", "图表核对", [("report.docx", original)], False)
            state = app.read_project(folder)
            app.bibliography(folder, state, lambda *_: {"fields": {}})
            app.save(folder / "state.json", state)
            source = state["sources"][0]["source"]
            images = [dict(location=meta["location"], media_hash=meta["media_hash"],
                           status="transcribed", method="visual_transcription",
                           review_note="已核对原图", text="经核对的转录") for meta, _ in app.ingest.images(original)]
            adapter = {"source_hash": state["sources"][0]["hash"], "images": images}
            with patch.object(app.ingest, "parse_document", side_effect=AssertionError("Premature formal parse")), patch.object(
                app.ingest, "images", side_effect=AssertionError("Repeated image scan")
            ):
                app.mutate(folder, state["revision"], state["phase"], adapters={source: adapter})
            self.assertFalse((folder / "library" / "parsed").exists())
            adapter_path = folder / "adapters.json"
            app.save(adapter_path, {source: adapter})
            self.assertEqual(app.retrieve.plan(folder, "first-parse", adapter_path=adapter_path)["metrics"]["parsed"], 1)
            with patch.object(app.ingest, "parse_document", side_effect=AssertionError("Unexpected reparse")):
                self.assertEqual(app.parsed_upload(folder, source, adapter)["parse_status"], "parsed")
                self.assertEqual(app.retrieve.plan(folder, "cached-adapter", adapter_path=adapter_path)["metrics"]["parse_reused"], 1)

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
            self.assertTrue(any("DeepSeek 无法识别资料中的图片" in item.value for item in ui.warning))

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
            next(button for button in ui.button if button.label == "清空并返回新建项目").click().run()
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
                    self.assertEqual(ui.selectbox(key="new-ai-chatgpt-effort").value, "medium")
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
            next(button for button in ui.button if button.label == "清空并返回新建项目").click().run()
            self.assertIn("项目正在处理，任务结束后才能返回新建项目。", [error.value for error in ui.error])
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
            ui.run()
            self.assertEqual(ui.main.button[-1].label, "返回新建项目")
            ui.main.button[-1].click().run()
            self.assertTrue(folder.exists())
            next(button for button in ui.button if button.label == "取消").click().run()
            self.assertTrue(folder.exists())
            self.assertEqual(app.read_project_key(folder, CREDENTIAL_SECRET), "saved-key")

            ui.main.button[-1].click().run()
            next(button for button in ui.button if button.label == "清空并返回新建项目").click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(folder.exists())
            self.assertEqual(app.projects("local-dev"), [other / "state.json"])
            self.assertEqual(ui.session_state["route"], "new")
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
            self.assertEqual(headings, ["#### 项目资料", "#### 图表转录", "#### 资料信息", "#### 信息提取"])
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

            def extract_title(_instructions, payload, *, api_key, **settings):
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
