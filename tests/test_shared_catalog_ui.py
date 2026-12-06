"""Local shared catalog entrypoints, without changing historical project data."""
from contextlib import closing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app import storage, workflow as app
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

    def test_cloud_session_cannot_open_shared_local_library(self):
        with TemporaryDirectory() as scratch, patch.dict(os.environ, {
                "RESEARCH_DATA_DIR": scratch, "RESEARCH_LOCAL_DEV": "0"}):
            ui = AppTest.from_file(str(app.ROOT/"streamlit_app.py"))
            ui.session_state["route"] = "shared-search"
            ui.run()
            self.assertFalse(ui.exception)
            self.assertFalse((Path(scratch)/"unified"/"research.db").exists())
            self.assertFalse(any(b.key == "nav-shared-search" for b in ui.button))
