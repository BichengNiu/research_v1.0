"""Transfer contracts use actual accepted source and frozen selection fixtures."""
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED
import unittest

from research_app import host, library_ingest, library_projects, library_transfer as transfer, projects, storage
from research_core import common
from test_synthesize import retrieval


def compare(_, payload):
    return {eid: dict(relation="pending", related_ids=[], increment="", reason="测试")
            for eid in payload["targets"]}


def select_model(_, payload):
    ids = [row["id"] for row in payload["atoms"]]
    if "first" in payload:
        return {"decisions": dict.fromkeys(ids)}
    return {"decisions": {eid: dict(role="direct", reason="测试选证") for eid in ids}}


def accepted(root, title="source.txt", content=None):
    if content is None:
        content = "机构A预计2026年石油GDP增长6.5%。".encode()
    with patch.object(host, "model", return_value={"fields": {}}):
        folder, _ = library_ingest.initialize_batch(root, [(title, content)], provider="deepseek",
                                                    api_key="fixture-secret-key", credential_secret="fixture-secret")
    retrieval(folder, "fixture")
    state = projects.read_project(folder)
    state.update(phase="evidence_review", catalog_run="fixture-catalog")
    projects.save(folder / "state.json", state)
    library_ingest.publish_batch(root, folder, compare)
    library_ingest.finish_batch(root, folder)


def repack(data, change):
    with ZipFile(BytesIO(data)) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    change(files)
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for name, raw in files.items():
            archive.writestr(name, raw)
    return buffer.getvalue()


def update_file(files, name, value):
    raw = common.canonical(value)
    manifest = common.decode(files["manifest.json"])
    manifest["files"][name] = {"sha256": common.digest(raw)[7:], "size": len(raw)}
    files["manifest.json"] = common.canonical(manifest)
    files[name] = raw


class TransferContracts(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "online"
        accepted(self.root)

    def test_library_only_has_no_credentials_or_raw_inputs(self):
        pid = library_projects.create(self.root, "研究项目", "石油GDP预测")
        folder = library_projects.folder_for(self.root, pid)
        folder.mkdir(parents=True)
        projects.save_project_key(folder, "fixture-secret-key", "fixture-secret")
        data = transfer.export_package(self.root, "library")
        package = transfer.read_package(data)
        self.assertEqual(package.scope, "library")
        self.assertEqual(len(package.rows["source_versions"]), 1)
        self.assertTrue(package.rows["atom_versions"])
        self.assertFalse(package.rows["projects"])
        self.assertFalse(package.objects)
        with ZipFile(BytesIO(data)) as archive:
            self.assertEqual(set(archive.namelist()), {"manifest.json", "library.json", "projects.json"})
            self.assertNotIn(b"fixture-secret-key", b"".join(archive.read(n) for n in archive.namelist()))

    def test_workspace_contains_all_frozen_selection_candidates(self):
        pid = library_projects.create(self.root, "研究项目", "石油GDP预测")
        run, verified = library_projects.select(self.root, pid, {}, "确认范围", select_model)
        with closing(storage.open_library(self.root / "research.db")) as db:
            head = transfer.library_changes.head(db)
        package = transfer.read_package(transfer.export_package(self.root))
        self.assertEqual(package.scope, "workspace")
        self.assertEqual(package.rows["projects"][0]["id"], pid)
        self.assertEqual(package.rows["selection_runs"][0]["audit_hash"], verified[3])
        self.assertEqual(package.rows["selection_runs"][0]["run_id"], run)
        self.assertEqual(len(package.rows["project_files"]), 4)
        with closing(storage.open_library(self.root / "research.db")) as db:
            self.assertEqual(transfer.library_changes.head(db), head)

    def test_tampering_unsafe_names_and_rehashed_invalid_identity_are_rejected(self):
        data = transfer.export_package(self.root, "library")
        with self.assertRaises(ValueError):
            transfer.read_package(repack(data, lambda files: files.update({"../escape": b"bad"})))
        with self.assertRaisesRegex(ValueError, "清单"):
            transfer.read_package(repack(data, lambda files: files.update({"library.json": b"{}"})))
        with self.assertRaisesRegex(ValueError, "哈希"):
            transfer.read_package(repack(data, lambda files: files.update(
                {"library.json": b"X" + files["library.json"][1:]})))
        def tamper(files):
            rows = common.decode(files["library.json"])
            atom = rows["atom_versions"][0]
            payload = common.decode(atom["payload"])
            payload["summary"] = "被篡改"
            atom["payload"] = storage.encode(payload)
            update_file(files, "library.json", rows)
        with self.assertRaisesRegex(ValueError, "原子信息"):
            transfer.read_package(repack(data, tamper))

    def test_running_workspace_and_corrupt_artifact_are_rejected(self):
        pid = library_projects.create(self.root, "研究项目", "石油GDP预测")
        run, _ = library_projects.select(self.root, pid, {}, "确认范围", select_model)
        with closing(storage.open_library(self.root / "research.db")) as db:
            state = library_projects.read_state(db, pid)
            with storage.transaction(db):
                library_projects.save_state(db, pid, dict(state, phase="synthesis_queued"))
        with self.assertRaisesRegex(ValueError, "待处理"):
            transfer.export_package(self.root)
        self.assertTrue(transfer.export_package(self.root, "library"))
        with closing(storage.open_library(self.root / "research.db")) as db:
            with storage.transaction(db):
                library_projects.save_state(db, pid, state)
            digest, = db.execute("SELECT hash FROM project_files WHERE project_id=? AND path=?",
                                 (pid, "output/" + run + "/report.html")).fetchone()
        (self.root / transfer.library_artifacts.object_path(digest)).write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "损坏"):
            transfer.export_package(self.root)
