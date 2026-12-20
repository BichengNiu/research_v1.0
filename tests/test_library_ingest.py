"""Real Retrieve publication -> shared SQLite, with deterministic model fixtures."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import unittest

from filelock import Timeout

from research_app import library_changes, library_ingest, storage
from research_app import projects as projects_mod
from research_core import common
from research_app import host
from research_app import jobs as jobs_mod
from research_core import ingest
from research_core import validate
from research_app.stages.extraction import batches, passes
from test_atom_workflow import word_document
from test_synthesize import retrieval


def mixed_intake(root, *, provider="deepseek", credential_secret="fixture-secret"):
    import pymupdf

    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((50, 50), "Annual growth was 4.5%.")
        page.insert_text((50, 86), "Emissions fell by 4.7%.")
        raw = pdf.tobytes()
    with patch.object(host, "model", return_value={"fields": {}}):
        folder, _ = library_ingest.initialize_batch(root, [
            ("report.docx", word_document()), ("estimates.pdf", raw),
            ("public.html", b"<html><body><h1>Public report</h1><p>Oil output was 5% higher.</p></body></html>"),
        ], provider=provider, api_key="fixture-key", credential_secret=credential_secret)
    state = projects_mod.read_project(folder)
    state.update(phase="retrieve_queued", retrieve_run="mixed-intake")
    projects_mod.save(folder / "state.json", state)
    return folder, state


def intake_model(prompt, payload, *, fail=False, **options):
    if "target" in payload:
        evidence = []
        reasons = {}
        for row in payload["target"]:
            cid, quote = row["chunk_id"], row["text"]
            numbers = validate.numeric_spans(row)
            reasons[cid] = "Checked original text"
            if not numbers or not numbers[0][2].endswith("%"):
                continue
            start, _, literal = numbers[0]
            evidence.append(dict(chunk_id=cid, quote=quote, quote_start=0, summary=quote, subjects=["Growth"],
                indicator="Growth", reference_period="2026", value_literal=literal,
                value_start=start, value=literal[:-1], unit="%",
                information_type="事实数据", information_subtype="水平数据", classification_reason="Printed value"))
        return dict(evidence=evidence, reasons=reasons)
    reviews = {}
    for row in payload["chunks"]:
        if fail and row["location"].startswith("page "):
            raise host.InvalidModelOutput('partial numeric range: {"id":"CH000","hash":"sha256:test"}')
        reviews[row["chunk_id"]] = dict(reason="Checked original text", reject={}, add=[], numbers={})
    return dict(reviews=reviews)


def pause_mixed_intake(folder, state):
    try:
        batches.retrieve_job(folder, state, lambda *args, **kwargs: intake_model(*args, **kwargs, fail=True))
    except passes.BatchReviewError as exc:
        jobs_mod.block_job(state, "retrieve_queued", exc, None)
        projects_mod.save(folder / "state.json", state)
    else:
        raise AssertionError("expected the PDF to remain pending")


class SharedIntake(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(host, "model", return_value={"fields": {}}))

    def initialize(self, uploads):
        return library_ingest.initialize_batch(self.root, uploads, provider="deepseek",
                    api_key="fixture-key", credential_secret="fixture-secret")

    @staticmethod
    def compare(prompt, payload):
        return {eid: {"relation": "pending", "related_ids": [],
                                   "increment": "", "reason": "模拟判断，待独立复核"}
                              for eid in payload["targets"]}

    def accepted(self, folder):
        # Existing deterministic annotations exercise the actual Retrieve plan/commit/finish.
        retrieval(folder, "fixture")
        state = projects_mod.read_project(folder)
        state.update(phase="evidence_review", catalog_run="fixture-catalog")
        projects_mod.save(folder / "state.json", state)

    def test_paused_pdf_allows_separate_confirmation_and_retry_of_remaining_source(self):
        folder, state = mixed_intake(self.root)
        pause_mixed_intake(folder, state)
        by_label = {row["label"]: row["source"] for row in state["sources"]}
        word, pdf, html = (by_label[label] for label in ("report.docx", "estimates.pdf", "public.html"))
        self.assertEqual(set(state["extraction_issues"]), {pdf})
        self.assertEqual([row["page"] for row in state["extraction_issues"][pdf]], [1, 1])
        with self.assertRaisesRegex(ValueError, "只能确认已验收"):
            library_ingest.publish_batch(self.root, folder, self.compare, sources=[pdf])
        self.assertEqual(library_ingest.publish_batch(self.root, folder, self.compare, sources=[word]), 1)
        self.assertEqual(library_ingest.publish_batch(self.root, folder, self.compare, sources=[word, html]), 1)
        self.assertEqual(library_ingest.committed_sources(self.root, state), {word, html})
        self.assertEqual(projects_mod.read_project(folder)["phase"], "blocked")
        self.assertTrue(folder.exists())
        state["phase"] = "retrieve_queued"
        with patch.object(batches, "prepare_atom_work", wraps=batches.prepare_atom_work) as work:
            batches.retrieve_job(folder, state, intake_model)
        self.assertEqual([call.args[1]["source"] for call in work.call_args_list], [pdf])
        projects_mod.save(folder / "state.json", state)
        self.assertEqual(library_ingest.publish_batch(self.root, folder, self.compare), 1)
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual({row["source"] for row in storage.current_atoms(db)}, {word, pdf, html})
        library_ingest.finish_batch(self.root, folder)
        self.assertFalse(folder.exists())

    def test_failed_remainder_can_be_discarded_after_subset_confirmation(self):
        folder, state = mixed_intake(self.root)
        pause_mixed_intake(folder, state)
        word = next(row["source"] for row in state["sources"] if row["label"] == "report.docx")
        self.assertEqual(library_ingest.publish_batch(self.root, folder, self.compare, sources=[word]), 1)
        with self.assertRaisesRegex(ValueError, "请先确认所有已验收"):
            library_ingest.discard_batch(self.root, folder, failed_only=True)
        self.assertTrue(folder.exists())
        html = next(row["source"] for row in state["sources"] if row["label"] == "public.html")
        self.assertEqual(library_ingest.publish_batch(self.root, folder, self.compare, sources=[html]), 1)
        library_ingest.discard_batch(self.root, folder, failed_only=True)
        self.assertFalse(folder.exists())
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual({row["source"] for row in storage.current_atoms(db)}, {word, html})

    def test_committed_batch_without_pending_review_still_cannot_be_discarded(self):
        folder, state = mixed_intake(self.root)
        pause_mixed_intake(folder, state)
        word = next(row["source"] for row in state["sources"] if row["label"] == "report.docx")
        library_ingest.publish_batch(self.root, folder, self.compare, sources=[word])
        state = projects_mod.read_project(folder)
        state.pop("extraction_issues"); state["error_type"] = "ValueError"
        projects_mod.save(folder / "state.json", state)
        with self.assertRaisesRegex(ValueError, "只可放弃"):
            library_ingest.discard_batch(self.root, folder)
        self.assertTrue(folder.exists())

    def test_paused_page_shows_plain_guidance_and_folds_technical_details(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as data, patch.dict("os.environ", {"RESEARCH_DATA_DIR": data, "RESEARCH_LOCAL_DEV": "1"}):
            root = Path(data) / "unified"
            folder, state = mixed_intake(root)
            pause_mixed_intake(folder, state)
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=60)
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            visible = " ".join(str(item.value) for item in [*ui.warning, *ui.markdown, *ui.caption])
            visible += " ".join(item.proto.body for item in ui.get("html"))
            self.assertIn("estimates.pdf", visible)
            self.assertIn("第 1 页", visible)
            self.assertIn("重试待处理资料", [button.label for button in ui.button])
            for internal in ("sha256:", "partial numeric range", "BatchReviewError", "sources/"):
                self.assertNotIn(internal, visible)
            details = [box for box in ui.expander if box.label == "技术细节"]
            self.assertEqual(len(details), 1)
            self.assertIn("partial numeric range", details[0].code[0].value)
            state.pop("extraction_unit_sources")
            state["error_detail"] += "\nunit not supported by literal/quoted unit context"
            projects_mod.save(folder / "state.json", state)
            ui.run()
            self.assertIn("重试待处理资料", [button.label for button in ui.button])
            discard = next(button for button in ui.button if button.label == "只放弃失败文件")
            self.assertTrue(discard.proto.disabled)
            self.assertTrue(any("上传订正版本" in caption.value for caption in ui.caption))

    def test_busy_write_lock_is_not_described_as_comparing_materials(self):
        from research_app import library_publish
        self.assertEqual(library_publish.stage_text(dict(stage="busy")), "等待其他写入完成。")
        self.assertEqual(library_publish.stage_text(dict(stage="commit")), "正在提交到资料库。")
        self.assertEqual(library_publish.stage_text(dict(stage="assess")), "正在对照已有资料并判断关系。")
        self.assertEqual(library_publish.stage_text(None), "正在对照已有资料并判断关系。")

    def test_row_location_names_csv_and_xlsx_rows_but_leaves_pdf_pages_alone(self):
        row = validate.row_location
        self.assertEqual(row(dict(kind="csv_row", location="line 7")), "第 7 行")
        self.assertEqual(row(dict(kind="tsv_row", location="lines 3-5")), "第 3–5 行")
        self.assertEqual(row(dict(kind="csv_row", location="经济!A12:D12")), "工作表「经济」第 12 行")
        self.assertEqual(row(dict(kind="csv_row", location="page 2/table 1/row 4", page=2)), "")
        self.assertEqual(row(dict(kind="paragraph", location="line 7")), "")

    def test_unit_pause_says_unit_to_verify_and_locates_rows(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as data, patch.dict("os.environ", {"RESEARCH_DATA_DIR": data, "RESEARCH_LOCAL_DEV": "1"}):
            folder, state = mixed_intake(Path(data) / "unified")
            pause_mixed_intake(folder, state)
            pdf, = [row["source"] for row in state["sources"] if row["label"] == "estimates.pdf"]
            state["extraction_issues"][pdf] = [dict(page=None, row="工作表「经济」第 12 行", text="GDP 增长 5"),
                                               dict(page=None, row="第 7 行", text="出口 3"),
                                               dict(page=3, row="", text="进口 2")]
            state["extraction_unit_sources"] = [pdf]
            projects_mod.save(folder / "state.json", state)
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=60)
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            visible = " ".join(item.proto.body for item in ui.get("html"))
            for expected in ("单位待核对", "工作表「经济」第 12 行 · GDP 增长 5", "第 7 行 · 出口 3", "第 3 页 · 进口 2"):
                self.assertIn(expected, visible)

    def test_failed_csv_and_xlsx_blocks_record_their_row(self):
        with TemporaryDirectory() as data, patch.dict("os.environ", {"RESEARCH_DATA_DIR": data, "RESEARCH_LOCAL_DEV": "1"}):
            folder, state = mixed_intake(Path(data) / "unified")
            pause_mixed_intake(folder, state)
            rows = [row for rows in state["extraction_issues"].values() for row in rows]
            self.assertTrue(rows)
            self.assertTrue(all("row" in row for row in rows))

    def test_single_model_unit_failure_can_be_retried(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as data, patch.dict("os.environ", {"RESEARCH_DATA_DIR": data, "RESEARCH_LOCAL_DEV": "1"}):
            folder, state = mixed_intake(Path(data) / "unified")
            pdf, = [row["source"] for row in state["sources"] if row["label"] == "estimates.pdf"]

            def model(prompt, payload, **options):
                if any(row["location"].startswith("page ") for row in payload.get("chunks", [])):
                    raise host.InvalidModelOutput(validate.UNIT_CONTEXT_ERROR)
                return intake_model(prompt, payload, **options)

            with self.assertRaises(passes.BatchReviewError) as failure:
                batches.retrieve_job(folder, state, model)
            jobs_mod.block_job(state, "retrieve_queued", failure.exception, None)
            projects_mod.save(folder / "state.json", state)
            self.assertEqual(set(state["extraction_issues"]), {pdf})
            self.assertEqual(state["extraction_unit_sources"], [pdf])
            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=60)
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            self.assertIn("重试待处理资料", [button.label for button in ui.button])
            self.assertIn("resume-ai-settings", {panel.key for panel in ui.expander})
            self.assertTrue(any("若原文件缺少明确的单位" in caption.value and "通常可以直接点「重试待处理资料」" in caption.value
                                for caption in ui.caption))
            state["phase"] = "retrieve_queued"
            with patch.object(batches, "prepare_atom_work", wraps=batches.prepare_atom_work) as work:
                batches.retrieve_job(folder, state, intake_model)
            self.assertEqual([call.args[1]["source"] for call in work.call_args_list], [pdf])
            self.assertEqual(state["phase"], "evidence_review")

    def test_mixed_unit_pause_keeps_retry_and_model_switch_for_other_files(self):
        from streamlit.testing.v1 import AppTest

        with TemporaryDirectory() as data, patch.dict("os.environ", {"RESEARCH_DATA_DIR": data, "RESEARCH_LOCAL_DEV": "1"}):
            folder, state = mixed_intake(Path(data) / "unified")
            paths = {row["label"]: row["source"] for row in state["sources"]}

            def model(prompt, payload, **options):
                for row in payload.get("chunks", []):
                    if row["location"].startswith("page "):
                        raise host.InvalidModelOutput(validate.UNIT_CONTEXT_ERROR)
                    if row["location"].startswith("HTML block"):
                        raise host.InvalidModelOutput("模型响应缺少正文判断")
                return intake_model(prompt, payload, **options)

            with self.assertRaises(passes.BatchReviewError) as failure:
                batches.retrieve_job(folder, state, model)
            jobs_mod.block_job(state, "retrieve_queued", failure.exception, None)
            projects_mod.save(folder / "state.json", state)
            self.assertEqual(set(state["extraction_issues"]), {paths["estimates.pdf"], paths["public.html"]})
            self.assertEqual(state["extraction_unit_sources"], [paths["estimates.pdf"]])

            ui = AppTest.from_file(str(jobs_mod.ROOT / "streamlit_app.py"), default_timeout=60)
            ui.session_state["route"] = "intake/" + folder.name
            ui.run()
            self.assertFalse(ui.exception)
            retry = next((button for button in ui.button if button.label == "重试待处理资料"), None)
            self.assertIsNotNone(retry)
            self.assertIn("resume-ai-settings", {panel.key for panel in ui.expander})
            guidance = [item.value for item in ui.caption if "上传订正版本" in item.value]
            self.assertEqual(len(guidance), 1)
            self.assertIn("estimates.pdf", guidance[0])
            self.assertNotIn("public.html", guidance[0])

    def test_discard_only_deletes_the_target_batch(self):
        old, _ = self.initialize([("old.txt", "机构A预计2026年石油GDP增长6.5%。".encode())])
        self.accepted(old)
        library_ingest.publish_batch(self.root, old, self.compare)
        folder, _ = self.initialize([("new.txt", b"New report")])
        library_ingest.discard_batch(self.root, folder)
        self.assertFalse(folder.exists())
        self.assertTrue(old.exists())
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(len(storage.current_atoms(db)), 1)
        new, _ = self.initialize([("new.txt", b"New report")])
        self.assertTrue(new.exists())

    def test_discard_rejects_a_queued_or_write_locked_batch(self):
        folder, _ = self.initialize([("report.txt", b"Report")])
        state = projects_mod.read_project(folder)
        projects_mod.save(folder / "state.json", dict(state, phase="retrieve_queued"))
        with self.assertRaises(ValueError):
            library_ingest.discard_batch(self.root, folder)
        projects_mod.save(folder / "state.json", state)
        with projects_mod.project_lock(folder), ThreadPoolExecutor() as pool:
            with self.assertRaises(Timeout):
                pool.submit(library_ingest.discard_batch, self.root, folder).result()
        self.assertTrue(folder.exists())

    def test_discard_rejects_a_published_batch_even_with_stale_state(self):
        folder, _ = self.initialize([("first.txt", "机构A预计2026年石油GDP增长6.5%。".encode())])
        self.accepted(folder)
        accepted = projects_mod.read_project(folder)
        library_ingest.publish_batch(self.root, folder, self.compare)
        with self.assertRaises(ValueError):
            library_ingest.discard_batch(self.root, folder)
        projects_mod.save(folder / "state.json", accepted)
        with self.assertRaises(ValueError):
            library_ingest.discard_batch(self.root, folder)
        self.assertTrue(folder.exists())

    def test_discard_rejects_non_uuid_and_outside_paths(self):
        folder, _ = self.initialize([("report.txt", b"Report")])
        invalid = folder.parent / "not-a-uuid"
        invalid.mkdir()
        for target in (invalid, folder.parent, self.root / folder.name):
            with self.subTest(target=target), self.assertRaises(ValueError):
                library_ingest.discard_batch(self.root, target)
        self.assertTrue(invalid.exists())
        self.assertTrue(folder.exists())

    def test_two_independent_batches_and_pre_ai_dedup(self):
        first = "机构A预计2026年石油GDP增长6.5%。\n机构A认为石油增产是增长动力。\n".encode()
        second = "机构B认为生产配额放宽促进产出增长。\n".encode()
        folder, duplicates = self.initialize([("first.txt", first)])
        self.assertEqual(duplicates, [])
        self.assertEqual(folder.parent, self.root / ".intake")
        with self.assertRaises(ValueError):
            self.initialize([("second.txt", second)])
        self.accepted(folder)
        self.assertEqual(library_ingest.publish_batch(self.root, folder, self.compare), 1)
        self.assertEqual(library_ingest.publish_batch(self.root, folder, self.compare), 0)
        with patch.object(jobs_mod, "initialize_workspace", side_effect=AssertionError("duplicate reached AI")):
            self.assertEqual(self.initialize([("renamed.txt", first)]), (None, ["renamed.txt"]))
        later, duplicates = self.initialize([("duplicate.txt", first), ("second.txt", second)])
        self.assertEqual(duplicates, ["duplicate.txt"])
        self.accepted(later)
        self.assertEqual(library_ingest.publish_batch(self.root, later, self.compare), 1)
        with closing(storage.open_library(self.root / "research.db")) as db:
            rows = storage.current_atoms(db)
            self.assertEqual(len(rows), 3)
            self.assertEqual(len({row["source_id"] for row in rows}), 2)
            self.assertEqual(library_changes.head(db)[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM increments").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT count(*) FROM projects").fetchone(), (0,))
            for row in rows:
                self.assertFalse((self.root / row["source"]).exists())
                self.assertTrue(row["quote"])
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='chunks'").fetchone())
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='sync_batches'").fetchone())

    def test_batch_id_and_source_paths_follow_uploaded_bytes(self):
        # Cassette replay needs identical evidence IDs across independent runs of the same uploads.
        uploads = [("a.txt", "机构A预计2026年石油GDP增长6.5%。\n".encode()), ("b.txt", "机构B认为产出增长。\n".encode())]
        first, _ = self.initialize(uploads)
        with TemporaryDirectory() as other:
            again, _ = library_ingest.initialize_batch(Path(other), uploads, provider="deepseek",
                        api_key="fixture-key", credential_secret="fixture-secret")
            self.assertEqual(again.name, first.name)
            self.assertEqual(projects_mod.read_project(again)["sources"], projects_mod.read_project(first)["sources"])
            changed, _ = library_ingest.initialize_batch(Path(other) / "changed", uploads[:1],
                        provider="deepseek", api_key="fixture-key", credential_secret="fixture-secret")
            self.assertNotEqual(changed.name, first.name)
        self.assertTrue(projects_mod.UUID.fullmatch(first.name))
        with self.assertRaisesRegex(ValueError, "入库批次已存在"):
            jobs_mod.initialize_workspace(self.root / ".intake", "资料入库", uploads, provider="deepseek",
                api_key="fixture-key", credential_secret="fixture-secret", scoped_sources=True)

    def test_web_intake_scoped_capture_and_duplicate(self):
        url = "https://example.org/research"
        raw = b"<html><head><title>Energy study</title></head><body><article><p>Energy output expands as producers increase investment and improve the reliability of electricity supplies across the region.</p></article></body></html>"
        with patch.object(host, "public_html", return_value=(raw, url, {})):
            folder, duplicates = library_ingest.initialize_web_batch(self.root, url,
                provider="deepseek", api_key="fixture-key", credential_secret="fixture-secret")
        self.assertEqual(duplicates, [])
        state = projects_mod.read_project(folder)
        self.assertEqual(state["phase"], "bibliography_review")
        self.assertTrue(state["sources"][0]["source"].startswith("sources/" + folder.name + "/web/"))
        source = state["sources"][0]
        captures = ingest.capture_receipts(folder / "library/web",
            [{"source": source["source"], "source_hash": source["hash"]}])
        self.assertEqual(captures[0]["raw_hash"], common.digest(raw))
        self.assertFalse((self.root / "artifacts").exists())
        self.assertFalse((self.root / source["source"]).exists())

    def test_cleanup_preserves_only_accepted_shared_data(self):
        raw = "机构A认为石油增产是增长动力。".encode()
        folder, _ = self.initialize([("first.txt", raw)])
        with self.assertRaises(ValueError):
            library_ingest.finish_batch(self.root, folder)
        self.accepted(folder)
        library_ingest.publish_batch(self.root, folder, self.compare)
        source = projects_mod.read_project(folder)["sources"][0]["source"]
        self.assertFalse((self.root / source).exists())
        self.assertTrue((folder / source).exists())
        with closing(storage.open_library(self.root / "research.db")) as db:
            atom, = storage.current_atoms(db)
            version = storage.atom_version(atom["source_hash"], atom)
            with storage.transaction(db):
                db.execute("UPDATE atom_versions SET payload='{}' WHERE hash=?", (version,))
            with self.assertRaises(ValueError):
                library_ingest.finish_batch(self.root, folder)
            self.assertTrue(folder.exists())
            with storage.transaction(db):
                db.execute("UPDATE atom_versions SET payload=? WHERE hash=?", (storage.encode(atom), version))
        library_ingest.finish_batch(self.root, folder)
        self.assertFalse(folder.exists())
        self.assertFalse((self.root / source).exists())
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(storage.current_atoms(db), [atom])
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='chunks'").fetchone())

    def test_failed_batch_does_not_leave_new_source_files(self):
        folder, _ = self.initialize([
            ("first.txt", "机构A认为石油增产是增长动力。".encode()),
            ("second.txt", "机构B认为生产配额放宽促进产出增长。".encode()),
        ])
        self.accepted(folder)
        state = projects_mod.read_project(folder)
        second = state["sources"][1]["source"]
        (folder / second).write_text("tampered", encoding="utf8")
        with self.assertRaises(ValueError):
            library_ingest.publish_batch(self.root, folder, self.compare)
        self.assertFalse(any(p.is_file() for p in (self.root / "sources").rglob("*")))
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sources").fetchone(), (0,))
            self.assertEqual(library_changes.head(db)[0], 0)

    def test_assessment_failure_and_concurrent_write_do_not_publish(self):
        first, _ = self.initialize([("first.txt", "机构A预计2026年石油GDP增长6.5%。\n".encode())])
        self.accepted(first)
        self.assertEqual(library_ingest.publish_batch(self.root, first,
            lambda *_: self.fail("first document must not call comparison model")), 1)
        library_ingest.finish_batch(self.root, first)
        with closing(storage.open_library(self.root / "research.db")) as db:
            baseline = storage.current_atoms(db)
            baseline_count = db.execute("SELECT count(*) FROM increments").fetchone()
        folder, _ = self.initialize([("second.txt",
            "机构A认为石油增产是增长动力。\n".encode())])
        self.accepted(folder)
        with self.assertRaises(ValueError):
            library_ingest.publish_batch(self.root, folder, lambda *_: {"invalid": True})
        self.assertFalse(any(p.is_file() for p in (self.root / "sources").rglob("*")))
        def concurrent(prompt, payload):
            with closing(storage.open_library(self.root / "research.db")) as db:
                with storage.transaction(db):
                    db.execute("INSERT INTO projects VALUES ('concurrent','Project','Question')")
            return self.compare(prompt, payload)
        with self.assertRaisesRegex(ValueError, "library changed"):
            library_ingest.publish_batch(self.root, folder, concurrent)
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(storage.current_atoms(db), baseline)
            self.assertEqual(db.execute("SELECT count(*) FROM increments").fetchone(), baseline_count)
            self.assertEqual(db.execute("SELECT count(*) FROM projects").fetchone(), (1,))
        self.assertEqual(library_ingest.publish_batch(self.root, folder, self.compare), 1)

    def test_unaccepted_and_tampered_source_never_publishes(self):
        folder, _ = self.initialize([("first.txt", "机构A认为石油增产是增长动力。".encode())])
        with self.assertRaises(ValueError):
            library_ingest.publish_batch(self.root, folder, self.compare)
        self.accepted(folder)
        source = projects_mod.read_project(folder)["sources"][0]["source"]
        (folder / source).write_text("tampered", encoding="utf8")
        with self.assertRaises(ValueError):
            library_ingest.publish_batch(self.root, folder, self.compare)
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(storage.current_atoms(db), [])
            self.assertEqual(library_changes.head(db)[0], 0)


if __name__ == "__main__":
    unittest.main()
