"""Local shared catalog entrypoints, without changing historical project data."""
from contextlib import closing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app import library_projects, storage, workflow as app
from streamlit.testing.v1 import AppTest


class SharedCatalogUI(unittest.TestCase):
    def test_search_reads_shared_atoms_and_keeps_legacy_data(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            root = Path(scratch)
            old = root / "old-project.json"
            old.write_text("untouched", encoding="utf-8")
            with closing(storage.open_library(root/"unified"/"research.db")) as db, storage.transaction(db):
                storage.add_source(db, "source", "digest", "sources/report.txt",
                    {"bibliography": {"title": {"value": "石油报告"}}}, [])
                atom = {"source_id": "source", "claim_id": "claim", "source": "sources/report.txt",
                        "summary": "石油经济增长", "quote": "石油经济增长", "information_type": "事实事件"}
                version = storage.put_atom(db, "digest", atom)
                db.execute("INSERT INTO increments VALUES (?,?)",
                           (version, storage.encode({"relation": "new", "increment": "增长"})))
            ui = AppTest.from_file(str(app.ROOT/"streamlit_app.py")).run()
            ui.button(key="nav-shared-search").click().run()
            self.assertFalse(ui.exception)
            next(w for w in ui.text_input if w.label == "搜索信息").set_value("石油").run()
            self.assertFalse(ui.exception)
            self.assertEqual(ui.dataframe[0].value.iloc[0]["信息"], "石油经济增长")
            self.assertEqual(ui.dataframe[0].value.iloc[0]["增量关系"], "全新信息")
            next(w for w in ui.selectbox if w.label == "增量关系").set_value("update").run()
            self.assertFalse(ui.dataframe)
            self.assertEqual(old.read_text(encoding="utf-8"), "untouched")

    def test_intake_is_independent_of_project(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1"}):
            ui = AppTest.from_file(str(app.ROOT/"streamlit_app.py")).run()
            ui.button(key="nav-shared-intake").click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(ui.file_uploader)
            self.assertFalse(any(w.label == "项目名称" for w in ui.text_input))
            next(b for b in ui.button if b.label == "初始化入库批次").click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(any("API Key" in e.value for e in ui.error))
            with closing(storage.open_library(Path(scratch)/"unified"/"research.db")) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM projects").fetchone(), (0,))

    def test_cloud_session_cannot_open_shared_local_library(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "0"}):
            ui = AppTest.from_file(str(app.ROOT/"streamlit_app.py"))
            ui.session_state["route"] = "shared-search"
            ui.run()
            self.assertFalse(ui.exception)
            self.assertFalse((Path(scratch)/"unified"/"research.db").exists())
            self.assertFalse(any(b.key == "nav-shared-search" for b in ui.button))


    def test_intake_uses_existing_review_and_publishes_to_shared_library(self):
        from research_app import library_ingest
        from test_synthesize import retrieval
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            root = Path(scratch) / "unified"
            with patch.object(app.host, "model", return_value={"fields": {}}):
                folder, _ = library_ingest.initialize_batch(root, [
                    ("first.txt", "机构A预计2026年石油GDP增长6.5%。".encode())],
                    provider="deepseek", api_key="fixture-key", credential_secret="fixture-secret")
            ui = AppTest.from_file(str(app.ROOT/"streamlit_app.py")).run()
            ui.button(key="nav-shared-intake").click().run()
            next(b for b in ui.button if b.label == "继续入库批次").click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(any(b.label == "开始提取" for b in ui.button))
            self.assertFalse(any(b.label == "添加资料" for b in ui.button))
            retrieval(folder, "fixture")
            state = app.read_project(folder)
            state.update(phase="evidence_review", catalog_run="fixture-catalog")
            app.save(folder/"state.json", state)
            ui.run()
            with patch.object(app, "job_generator", return_value=lambda p,x: {"decisions": {
                eid: dict(relation="pending", related_ids=[], increment="", reason="模拟")
                for eid in x["targets"]}}):
                next(b for b in ui.button if b.label == "确认入库").click().run()
            self.assertFalse(ui.exception)
            with closing(storage.open_library(root/"research.db")) as db:
                self.assertEqual(len(storage.current_atoms(db)), 1)
                self.assertEqual(db.execute("SELECT count(*) FROM projects").fetchone()[0], 0)
            next(b for b in ui.button if b.label == "返回资料库").click().run()
            self.assertFalse(ui.exception)


    def test_shared_project_creation_and_selection_need_no_project_upload(self):
        from research_app import library_ingest
        from test_synthesize import retrieval
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "1", "RESEARCH_LOCAL_KEY": "fixture-secret"}):
            root = Path(scratch) / "unified"
            with patch.object(app.host, "model", return_value={"fields": {}}):
                batch, _ = library_ingest.initialize_batch(root, [
                    ("first.txt", "机构A预计2026年石油GDP增长6.5%。".encode())],
                    provider="deepseek", api_key="fixture-key", credential_secret="fixture-secret")
            retrieval(batch, "fixture")
            state = app.read_project(batch)
            state.update(phase="evidence_review", catalog_run="fixture-catalog")
            app.save(batch/"state.json", state)
            library_ingest.publish_batch(root, batch, lambda *_: {})
            ui = AppTest.from_file(str(app.ROOT/"streamlit_app.py")).run()
            ui.button(key="nav-shared-projects").click().run()
            self.assertFalse(ui.file_uploader)
            next(w for w in ui.text_input if w.label == "项目名称").set_value("石油研究")
            next(w for w in ui.text_area if w.label == "研究问题").set_value("石油GDP")
            with patch.object(app.host, "model", side_effect=AssertionError("creation must not call AI")):
                next(b for b in ui.button if b.label == "创建研究项目").click().run()
            self.assertFalse(ui.exception)
            with closing(storage.open_library(root/"research.db")) as db:
                pid = library_projects.list_projects(db)[0]["id"]
            folder = library_projects.folder_for(root, pid)
            app.save_project_key(folder, "fixture-key", "fixture-secret")
            def model(prompt, payload):
                ids = [row["id"] for row in payload["atoms"]]
                return ({"reviewed_ids": ids, "changes": {}} if "first" in payload else
                        {"decisions": {eid: dict(role="direct", reason="测试") for eid in ids}})
            next(w for w in ui.checkbox if w.label == "确认研究范围").check()
            with patch.object(app, "job_generator", return_value=model):
                next(b for b in ui.button if b.label == "开始选证").click().run()
            self.assertFalse(ui.exception)
            with closing(storage.open_library(root/"research.db")) as db:
                state = library_projects.read_state(db, pid)
                self.assertEqual(state["phase"], "evidence_review")
                self.assertEqual(len(storage.selected_atoms(db, pid, state["catalog_run"])), 1)
            self.assertFalse((folder/"sources").exists())
            self.assertFalse((folder/"library").exists())
