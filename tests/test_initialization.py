"""Initialization boundary and real Word fixture with simulated AI transport."""
from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
from time import perf_counter, sleep
import unittest
from unittest.mock import patch

from research_app import chatgpt
from research_core import common
from research_app import host
from research_app import jobs as jobs_mod
from research_core import ingest
from research_app.stages.synthesis import collaboration as collaboration_mod
from research_core import retrieve
from research_app import calls as calls_mod, intake as intake_mod, projects as projects_mod
from test_atom_workflow import staged_project
from word_fixture import word_fixture


class Initialization(unittest.TestCase):
    def test_initialization_logs_stages_and_writes_only_final_state(self):
        terminal = StringIO()
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(host, "model", return_value={"fields": {}}), \
                patch.object(projects_mod, "save", wraps=projects_mod.save) as save, redirect_stderr(terminal):
            folder = jobs_mod.initialize_workspace(Path(scratch) / "private-owner", "private-project", [("private-file.txt", b"private text")],
                                    provider="deepseek", api_key="private-key", credential_secret="private-secret")
            state = projects_mod.read_project(folder)
        save.assert_called_once()
        self.assertEqual(state["phase"], "bibliography_review")
        self.assertEqual(state["revision"], 1)
        log = terminal.getvalue()
        for label in ("保存原件", "加密保存项目凭据", "准备 AI 连接", "扫描资料", "识别书目",
                      "线程排队", "保存核对状态", "发布项目"):
            self.assertIn(label, log)
        self.assertIn(f"[项目初始化 {folder.name}]", log)
        self.assertRegex(log, r"完成 \(\d+\.\d{3}s\)")
        self.assertNotIn("private", log)

    def test_analysis_framework_real_word(self):
        raw = word_fixture()[1]
        for provider in ("deepseek", "chatgpt"):
            with self.subTest(provider=provider), TemporaryDirectory() as scratch, patch.dict(
                os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
            ):
                events = []
                lock = Lock()
                def model(*args, **kwargs):
                    start = perf_counter()
                    sleep(0.1)
                    with lock:
                        events.append(("book", start, perf_counter()))
                    return {"fields": {}}
                def picture(*args, **kwargs):
                    start = perf_counter()
                    sleep(0.1)
                    with lock:
                        events.append(("image", start, perf_counter()))
                    return "模拟图表转录"
                def pair(*args, **kwargs):
                    start = perf_counter()
                    sleep(0.1)
                    with lock:
                        events.append(("pair", start, perf_counter()))
                    return "第三张图", "第四张图"
                with patch.object(chatgpt, "check_login") as login, patch.object(host, "model", side_effect=model), patch.object(
                    chatgpt, "generate", side_effect=model
                ), patch.object(chatgpt, "transcribe_image", side_effect=picture), patch.object(
                    chatgpt, "transcribe_image_pair", side_effect=pair
                ), patch.object(
                    ingest, "parse_document", side_effect=AssertionError("Premature formal parse")
                ), patch.object(host, "lookup", side_effect=AssertionError("Unexpected lookup")), patch.object(
                    collaboration_mod, "run", side_effect=AssertionError("Unexpected peer review")
                ):
                    start = perf_counter()
                    folder = jobs_mod.initialize_workspace(Path(scratch) / "intake", "Word", [("分析框架.docx", raw)],
                                            provider=provider, api_key="test-key" if provider == "deepseek" else None,
                                            credential_secret="test-secret")
                    elapsed = perf_counter() - start
                self.assertEqual(login.call_count, int(provider == "chatgpt"))
                state = projects_mod.read_project(folder)
                source = state["sources"][0]["source"]
                self.assertEqual(state["phase"], "bibliography_review")
                self.assertNotIn("parse_status", state["books"][source])
                self.assertFalse((folder / "library" / "parsed").exists())
                self.assertEqual(len(state["books"][source]["images"]), 4)
                self.assertEqual(sum(kind == "book" for kind, *_ in events), 1)
                self.assertEqual(sum(kind == "image" for kind, *_ in events), 2 if provider == "chatgpt" else 0)
                self.assertEqual(sum(kind == "pair" for kind, *_ in events), int(provider == "chatgpt"))
                self.assertEqual([row.get("draft") for row in state["books"][source]["images"]],
                                 [None] * 4 if provider == "deepseek" else
                                 ["模拟图表转录", "模拟图表转录", "第三张图", "第四张图"])
                if provider == "chatgpt":
                    book = next(event for event in events if event[0] == "book")
                    self.assertTrue(any(start < book[2] and end > book[1] for kind, start, end in events if kind == "image"))
                print(f"INITIALIZATION {provider}: {len(events)} calls, {elapsed:.3f}s; no formal parse or lookup", flush=True)
                # Only a later retrieval plan creates the canonical parse record.
                plan = retrieve.plan(folder, "formal-parse")
                self.assertEqual(plan["metrics"]["parsed"], 1)
                self.assertEqual(plan["jobs"][0]["action"], "blocked")

    def test_deepseek_initialization_does_not_call_vision(self):
        from test_streamlit_workflow import StreamlitWorkflow
        raw = StreamlitWorkflow.image_document()
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(host, "model", return_value={"fields": {}}) as model, \
                patch.object(chatgpt, "transcribe_image") as vision, \
                patch.object(chatgpt, "transcribe_image_pair") as pair:
            folder = jobs_mod.initialize_workspace(Path(scratch) / "intake", "Manual charts", [("report.docx", raw)], provider="deepseek",
                                    api_key="deepseek-test", credential_secret="test")
            state = projects_mod.read_project(folder)
            self.assertEqual(state["phase"], "bibliography_review")
            self.assertEqual(len(state["books"]["sources/001.docx"]["images"]), 2)
            self.assertTrue(all("draft" not in image for image in state["books"]["sources/001.docx"]["images"]))
            vision.assert_not_called()
            pair.assert_not_called()
            self.assertLessEqual(model.call_count, 1)

    def test_initialization_shared_workers_and_image_dedup(self):
        from test_streamlit_workflow import StreamlitWorkflow
        raw = StreamlitWorkflow.image_document()
        from zipfile import ZipFile
        from io import BytesIO
        modified = BytesIO()
        with ZipFile(BytesIO(raw)) as original, ZipFile(modified, "w") as copy:
            for name in original.namelist():
                copy.writestr(name, original.read(name))
            copy.writestr("test-fixture.txt", "different package")
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            active = peak = 0
            lock = Lock()
            # Sources are submitted while later ones are still being scanned, so hold every book call
            # until all four are in flight; the timeout only fails a run that cannot reach four.
            together = Barrier(4, timeout=5)
            def call(*args, **kwargs):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                together.wait()
                with lock:
                    active -= 1
                return {"fields": {}, "source_type": "report"}
            with patch.object(chatgpt, "check_login"), patch.object(chatgpt, "generate", side_effect=call) as books, patch.object(
                chatgpt, "transcribe_image", return_value="transcription"
            ) as images:
                folder = jobs_mod.initialize_workspace(Path(scratch) / "intake", "Parallel", [("a.docx", raw), ("b.docx", modified.getvalue()),
                    ("c.txt", b"third report"), ("d.txt", b"fourth report")], provider="chatgpt",
                    api_key=None, credential_secret=None)
            self.assertEqual(books.call_count, 4)
            self.assertEqual(images.call_count, 2)
            self.assertEqual(peak, 4)
            state = projects_mod.read_project(folder)
            self.assertEqual(len(state["books"]), 4)
            self.assertTrue(all(book["source_type"] == "report" for book in state["books"].values()))
            self.assertEqual(sum(len(rows) for rows in intake_mod.extraction_readiness(state)[1].values()), 4)
            with self.assertRaisesRegex(ValueError, "请先确认"):
                jobs_mod.mutate(folder, state["revision"], state["phase"], phase="retrieve_queued")
            self.assertFalse((folder / "library" / "parsed").exists())

    def test_repeated_word_image_read_and_hash_once_per_archive(self):
        from io import BytesIO
        from zipfile import ZipFile
        import xml.etree.ElementTree as ET
        stream = BytesIO()
        rels = '<Relationships><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image.png"/></Relationships>'
        with ZipFile(stream, "w") as archive:
            archive.writestr("word/_rels/document.xml.rels", rels)
            archive.writestr("word/media/image.png", b"test image")
        root = ET.Element("root")
        for _ in range(2):
            ET.SubElement(root, ingest.A + "blip", {ingest.R + "embed": "r1"})
        with ZipFile(stream) as archive, patch.object(archive, "read", wraps=archive.read) as read, \
                patch.object(ingest, "digest", wraps=ingest.digest) as digest:
            pictures = list(ingest.image_occurrences(archive, {"word/document.xml": root}))
            self.assertEqual(len(pictures), 2)
            self.assertNotEqual(pictures[0][0]["location"], pictures[1][0]["location"])
            self.assertEqual(pictures[0][0]["media_hash"], pictures[1][0]["media_hash"])
            self.assertEqual(sum(call.args[0] == "word/media/image.png" for call in read.call_args_list), 1)
            self.assertEqual(digest.call_count, 1)

    def test_lightweight_scan_does_not_call_formal_readers(self):
        from openpyxl import Workbook
        from io import BytesIO
        workbook=Workbook()
        workbook.active.append(["Title", "Workbook report"])
        workbook.active.append(["Value", 10])
        raw=BytesIO()
        workbook.save(raw)
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder=staged_project("test","Formats",[("a.txt",b"Title: Report"),("b.csv",b"Title,Report"),
                ("c.html",b"<html><head><title>Report</title></head><body><p>Text</p></body></html>"),
                ("d.xlsx",raw.getvalue())],False)
            state=projects_mod.read_project(folder)
            with patch.object(ingest,"parse",side_effect=AssertionError("Formal reader called")), patch.object(
                ingest,"parse_document",side_effect=AssertionError("Formal parse called")):
                intake_mod.bibliography(folder,state,lambda *_:{"fields":{}})
            self.assertEqual(len(state["books"]),4)
            self.assertFalse((folder/"library"/"parsed").exists())

    def test_text_and_csv_metadata_scan_streams_and_keeps_late_publication_clues(self):
        with TemporaryDirectory() as scratch:
            folder = Path(scratch)
            for suffix, separator in (("txt", ": "), ("csv", ",")):
                source = "report." + suffix
                body = ["Title" + separator + "Report"] + ["body" + str(i) for i in range(30)]
                body += ["publisher" + separator + "Institution"] + ["more" + str(i) for i in range(20)]
                (folder / source).write_text("\n".join(body), encoding="utf-8")
                with patch.object(Path, "read_bytes", side_effect=AssertionError("whole file read")):
                    blocks, images = intake_mod.initial_scan(folder, source)
                self.assertLessEqual(len(blocks), 20)
                self.assertTrue(any("Institution" in row["text"] for row in blocks))
                self.assertEqual(images, [])

    def test_initialization_failure_does_not_wait_for_other_running_call(self):
        from threading import Event
        entered, release, finished = Event(), Event(), Event()
        def generate(prompt, data):
            if data["blocks"][0]["text"] == "slow":
                entered.set()
                try:
                    release.wait(5)
                    return {"fields": {}}
                finally:
                    finished.set()
            self.assertTrue(entered.wait(2))
            raise ValueError("fast failure")
        try:
            with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
                folder = staged_project("test", "Failure", [("slow.txt", b"slow"), ("fail.txt", b"fail")], False)
                with self.assertRaisesRegex(ValueError, "fast failure"):
                    intake_mod.bibliography(folder, projects_mod.read_project(folder), generate)
                self.assertFalse(finished.is_set())
        finally:
            release.set()
            self.assertTrue(finished.wait(2))

    def test_metadata_only_image_inventory_does_not_read_full_image(self):
        from io import BytesIO
        from zipfile import ZipFile
        import xml.etree.ElementTree as ET
        stream = BytesIO()
        rels = '<Relationships><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image.png"/></Relationships>'
        with ZipFile(stream, "w") as archive:
            archive.writestr("word/_rels/document.xml.rels", rels)
            archive.writestr("word/media/image.png", b"test image")
        root = ET.Element("root")
        ET.SubElement(root, ingest.A + "blip", {ingest.R + "embed": "r1"})
        with ZipFile(stream) as archive, patch.object(archive, "read", wraps=archive.read) as read:
            pictures = list(ingest.image_occurrences(archive, {"word/document.xml": root}, include_data=False))
            self.assertEqual(pictures[0][0]["media_hash"], common.digest(b"test image"))
            self.assertIsNone(pictures[0][1])
            self.assertFalse(any(call.args[0] == "word/media/image.png" for call in read.call_args_list))

    def test_scanning_and_metadata_calls_overlap(self):
        from threading import Event
        entered = Event()
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}):
            folder = staged_project("test", "Pipeline", [("a.txt", b"First"), ("b.txt", b"Second")], False)
            real_scan = intake_mod.initial_scan
            def scan(folder, source, **kwargs):
                if source.endswith("002.txt"):
                    self.assertTrue(entered.wait(2), "First model call should begin before second scan finishes")
                return real_scan(folder, source, **kwargs)
            def model(*args):
                entered.set()
                return {"fields": {}}
            state = projects_mod.read_project(folder)
            with patch.object(intake_mod, "initial_scan", side_effect=scan):
                intake_mod.bibliography(folder, state, model)
            self.assertEqual(len(state["books"]), 2)

    def test_cancellation_is_rechecked_after_waiting_for_global_slot(self):
        from threading import Event, Thread
        from unittest.mock import Mock
        stopped, waiting = Event(), Event()
        transport = Mock()
        failures = []
        def check():
            waiting.set()
            if stopped.is_set():
                raise RuntimeError("stopped")
        generate = calls_mod.bounded(calls_mod.bounded(transport), before_call=check)
        def call():
            try:
                generate("test", {})
            except RuntimeError as exc:
                failures.append(str(exc))
        slots = calls_mod.SLOTS
        for _ in range(calls_mod.MAX_MODEL_CALLS):
            self.assertTrue(slots.acquire(timeout=2))
        worker = Thread(target=call)
        try:
            worker.start()
            self.assertTrue(waiting.wait(2))
            stopped.set()
        finally:
            for _ in range(calls_mod.MAX_MODEL_CALLS):
                slots.release()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        transport.assert_not_called()
        self.assertEqual(failures, ["stopped"])

    def test_unknown_publication_type_needs_confirmation(self):
        fields = {"title": {"value": "Report"}, "author": {"value": "Author"}}
        self.assertFalse(intake_mod.metadata_confirmed(fields, None))
        self.assertTrue(intake_mod.metadata_confirmed(fields, "report"))
        self.assertFalse(intake_mod.metadata_confirmed({"title": fields["title"]}, "report"))
        self.assertFalse(intake_mod.metadata_confirmed(fields, "journal_article"))
        self.assertTrue(intake_mod.metadata_confirmed(dict(fields, container={"value": "Journal"}), "journal_article"))
        self.assertFalse(intake_mod.metadata_confirmed(fields, "webpage"))
        self.assertTrue(intake_mod.metadata_confirmed(dict(fields, url={"value": "https://example.com"}), "webpage"))

    def test_metadata_model_input_is_bounded_without_changing_preview(self):
        blocks = [dict(chunk_id=f"metadata-{i}", location=f"line {i}", text="x" * 4000) for i in range(20)]
        def model(prompt, payload):
            self.assertEqual(len(payload["blocks"]), 20)
            self.assertLessEqual(sum(len(row["text"]) for row in payload["blocks"]), 16000)
            return {"fields": {}}
        intake_mod.extract_bibliography(blocks, model)
        self.assertTrue(all(len(row["text"]) == 4000 for row in blocks))

    def test_image_failure_rolls_back(self):
        raw = word_fixture()[1]
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(chatgpt, "check_login"), patch.object(chatgpt, "generate", return_value={"fields": {}}), patch.object(
            chatgpt, "transcribe_image", side_effect=ValueError("image failure")
        ), patch.object(chatgpt, "transcribe_image_pair", side_effect=ValueError("image failure")
        ):
            with self.assertRaisesRegex(ValueError, "image failure"):
                jobs_mod.initialize_workspace(Path(scratch) / "intake", "Word", [("分析框架.docx", raw)], provider="chatgpt",
                               api_key=None, credential_secret=None)
            self.assertFalse(list((Path(scratch) / "intake").iterdir()))

    def test_malformed_bibliography_retries_once_then_succeeds(self):
        malformed = {"title": {"value": "Report"}}
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(host, "model", side_effect=[malformed, {"fields": {}, "source_type": "report"}]) as model:
            folder = jobs_mod.initialize_workspace(Path(scratch) / "intake", "Retry", [("a.txt", b"Report")],
                                              provider="deepseek", api_key="test-key", credential_secret="test")
            state = projects_mod.read_project(folder)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(state["phase"], "bibliography_review")
        self.assertEqual(state["books"]["sources/001.txt"]["source_type"], "report")

    def test_malformed_bibliography_blocks_after_bounded_retry(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {"RESEARCH_DATA_DIR": scratch}), \
                patch.object(host, "model", return_value={"title": "Report"}) as model:
            with self.assertRaisesRegex(host.InvalidModelOutput, "书目字段格式错误"):
                jobs_mod.initialize_workspace(Path(scratch) / "intake", "Retry", [("a.txt", b"Report")],
                                         provider="deepseek", api_key="test-key", credential_secret="test")
            self.assertFalse(list((Path(scratch) / "intake").iterdir()))
        self.assertEqual(model.call_count, 2)

    def test_malformed_image_transcription_retries_without_voiding_siblings(self):
        raw = word_fixture()[1]
        original = chatgpt.transcribe_image
        calls = []
        lock = Lock()

        def picture(image, **_):
            with lock:
                calls.append(common.digest(image))
                first = len(calls) == 1
            # The real parser rejects the generator's fields-only JSON as a malformed transcription.
            return original(image) if first else "图表转录"

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(chatgpt, "check_login"), patch.object(chatgpt, "generate", return_value={"fields": {}}), \
                patch.object(chatgpt, "transcribe_image_pair", return_value=("第三张图", "第四张图")) as pair, \
                patch.object(chatgpt, "transcribe_image", side_effect=picture):
            folder = jobs_mod.initialize_workspace(Path(scratch) / "intake", "Word", [("report.docx", raw)],
                                              provider="chatgpt", api_key=None, credential_secret=None)
            images = projects_mod.read_project(folder)["books"]["sources/001.docx"]["images"]
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls.count(calls[0]), 2)
        pair.assert_called_once()
        self.assertEqual([row["draft"] for row in images], ["图表转录", "图表转录", "第三张图", "第四张图"])

    def test_pair_fallback_retries_only_the_malformed_image(self):
        raw = word_fixture()[1]
        pictures = list(ingest.images(raw))
        expected = {meta["media_hash"]: f"Draft {index}" for index, (meta, _) in enumerate(pictures, 1)}
        malformed = pictures[3][0]["media_hash"]
        calls = []
        lock = Lock()

        def picture(image, **_):
            digest = common.digest(image)
            with lock:
                calls.append(digest)
                first = calls.count(digest) == 1
            if digest == malformed and first:
                raise host.InvalidModelOutput("GPT 返回的图片转录格式有误，请重试。")
            return expected[digest]

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(chatgpt, "check_login"), patch.object(chatgpt, "generate", return_value={"fields": {}}), \
                patch.object(chatgpt, "transcribe_image_pair",
                             side_effect=host.InvalidModelOutput("incomplete")) as pair, \
                patch.object(chatgpt, "transcribe_image", side_effect=picture):
            folder = jobs_mod.initialize_workspace(Path(scratch) / "intake", "Word", [("report.docx", raw)],
                                              provider="chatgpt", api_key=None, credential_secret=None)
            images = projects_mod.read_project(folder)["books"]["sources/001.docx"]["images"]
        pair.assert_called_once()
        self.assertEqual(len(calls), 5)
        self.assertEqual(calls.count(malformed), 2)
        self.assertEqual({row["media_hash"]: row["draft"] for row in images}, expected)

    def test_incomplete_image_pair_retries_each_original(self):
        raw = word_fixture()[1]
        expected = {meta["media_hash"]: f"Draft {index}" for index, (meta, _) in enumerate(ingest.images(raw), 1)}
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(chatgpt, "check_login"), patch.object(chatgpt, "generate", return_value={"fields": {}}), patch.object(
            chatgpt, "transcribe_image_pair", side_effect=host.InvalidModelOutput("incomplete")
        ) as pair, patch.object(chatgpt, "transcribe_image", side_effect=lambda image, **_: expected[common.digest(image)]) as single:
            folder = jobs_mod.initialize_workspace(Path(scratch) / "intake", "Word", [("report.docx", raw)], provider="chatgpt",
                                    api_key=None, credential_secret=None)
            images = projects_mod.read_project(folder)["books"]["sources/001.docx"]["images"]
        pair.assert_called_once()
        self.assertEqual(single.call_count, 4)
        self.assertEqual({row["media_hash"]: row["draft"] for row in images}, expected)

    def test_image_pair_rejects_missing_or_empty_transcriptions(self):
        for result in ({"first": "First"}, {"first": "First", "second": "  "}):
            with self.subTest(result=result), patch.object(chatgpt, "generate", return_value=result):
                with self.assertRaises(host.InvalidModelOutput):
                    chatgpt.transcribe_image_pair(b"first", b"second")

    def test_images_without_text_stay_pending_instead_of_voiding_initialization(self):
        raw = word_fixture()[1]
        prompts = []

        def generate(prompt, payload, **options):
            prompts.append(prompt)
            if "two attached images" in prompt:
                return {"first": "", "second": " "}
            return {"text": "  "} if "attached image" in prompt else {"fields": {}}

        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(chatgpt, "check_login"), patch.object(chatgpt, "generate", side_effect=generate):
            folder = jobs_mod.initialize_workspace(Path(scratch) / "intake", "Word", [("report.docx", raw)],
                                              provider="chatgpt", api_key=None, credential_secret=None)
            state = projects_mod.read_project(folder)
        self.assertEqual(state["phase"], "bibliography_review")
        self.assertEqual([row["draft"] for row in state["books"]["sources/001.docx"]["images"]], [""] * 4)
        self.assertEqual(state["adapters"], {})
        # An empty reply is a finding, not a failure: no per-image fallback and no retry.
        self.assertEqual(len([prompt for prompt in prompts if "attached image" in prompt]), 4 - sum(
            "two attached images" in prompt for prompt in prompts))
        with patch.object(chatgpt, "generate", return_value={"text": None}):
            with self.assertRaises(host.InvalidModelOutput):
                chatgpt.transcribe_image(ingest.images(raw)[0][1])

    def test_login_failure_rolls_back_before_model_calls(self):
        terminal = StringIO()
        with TemporaryDirectory() as scratch, patch.dict(
            os.environ, {"RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}
        ), patch.object(chatgpt, "check_login", side_effect=ValueError("请登录")) as login, patch.object(
            chatgpt, "generate"
        ) as generate, redirect_stderr(terminal):
            with self.assertRaisesRegex(ValueError, "请登录"):
                jobs_mod.initialize_workspace(Path(scratch) / "intake", "Login", [("test.txt", b"Report")], provider="chatgpt",
                               api_key=None, credential_secret=None)
            login.assert_called_once()
            generate.assert_not_called()
            self.assertFalse(list((Path(scratch) / "intake").iterdir()))
        self.assertIn("准备 AI 连接 (chatgpt) | 失败 ValueError", terminal.getvalue())
        self.assertNotIn("请登录", terminal.getvalue())
