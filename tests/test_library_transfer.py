"""Transfer contracts use actual accepted source and frozen selection fixtures."""
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED
import unittest

from research_app import host, library_admin, library_changes, library_ingest, library_projects, library_transfer as transfer, projects, storage
from research_core import common
from selection_fixture import select
from test_synthesize import retrieval


def compare(_, payload):
    return {eid: dict(relation="pending", related_ids=[], increment="", reason="测试")
            for eid in payload["targets"]}


def select_model(_, payload):
    return select(payload, lambda row: dict(role="direct", reason="测试选证"))


def accepted(root, title="source.txt", content=None, extra=()):
    if content is None:
        content = "机构A预计2026年石油GDP增长6.5%。".encode()
    with patch.object(host, "model", return_value={"fields": {}}):
        folder, _ = library_ingest.initialize_batch(root, [(title, content), *extra], provider="deepseek",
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

    def test_rehashed_atom_cannot_certify_factual_truth(self):
        data = transfer.export_package(self.root, "library")
        def tamper(files):
            rows = common.decode(files["library.json"])
            row = rows["atom_versions"][0]
            previous = row["hash"]
            atom = common.decode(row["payload"])
            atom["status"] = "verified"
            row["payload"] = storage.encode(atom)
            row["hash"] = storage.atom_version(row["source_hash"], atom)
            for current in rows["atoms"]:
                if current["version_hash"] == previous:
                    current["version_hash"] = row["hash"]
            rows["increments"] = []
            update_file(files, "library.json", rows)
        with self.assertRaisesRegex(ValueError, "原子信息"):
            transfer.read_package(repack(data, tamper))

    def test_rehashed_selection_report_must_match_frozen_evidence(self):
        pid = library_projects.create(self.root, "研究项目", "石油GDP预测")
        run, _ = library_projects.select(self.root, pid, {}, "确认范围", select_model)
        package = transfer.read_package(transfer.export_package(self.root))
        by_path = {row["path"]: row for row in package.rows["project_files"]}
        report = by_path["output/" + run + "/report.html"]
        audit = by_path["output/" + run + "/audit.json"]

        def replace(row, raw):
            package.objects.pop(transfer.library_artifacts.object_path(row["hash"]))
            row["hash"] = common.digest(raw)
            package.objects[transfer.library_artifacts.object_path(row["hash"])] = raw

        replace(report, b"<html><body>Unrelated content</body></html>")
        payload = common.unseal(common.decode(package.objects[transfer.library_artifacts.object_path(audit["hash"])]))
        payload["files"]["report.html"] = report["hash"]
        replace(audit, common.canonical(common.seal(payload)))
        package.rows["selection_runs"][0]["audit_hash"] = audit["hash"]
        with self.assertRaisesRegex(ValueError, "检索报告内容"):
            transfer.verify_publications(package)

    def test_export_reuses_database_and_checks_size_before_reading_artifacts(self):
        pid = library_projects.create(self.root, "研究项目", "石油GDP预测")
        library_projects.select(self.root, pid, {}, "确认范围", select_model)
        with patch.object(storage, "open_library", wraps=storage.open_library) as opening:
            data = transfer.export_package(self.root)
        self.assertEqual([call.args[0] for call in opening.call_args_list], [self.root / "research.db"])
        with ZipFile(BytesIO(data)) as archive:
            limit = archive.getinfo("library.json").file_size + archive.getinfo("projects.json").file_size + 1
        with patch.object(transfer, "MAX_BYTES", limit), patch.object(common, "read_bytes", wraps=common.read_bytes) as reading:
            with self.assertRaisesRegex(ValueError, "大小限制"):
                transfer.export_package(self.root)
        self.assertFalse(any(Path(call.args[0]).parent.name == "artifacts" for call in reading.call_args_list))
        self.assertEqual(transfer.read_package(data).rows["projects"][0]["id"], pid)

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


    def test_import_library_then_workspace_and_repeat_without_model(self):
        pid = library_projects.create(self.root, "研究项目", "石油GDP预测")
        run, verified = library_projects.select(self.root, pid, {}, "确认范围", select_model)
        local = self.root.parent / "local"
        library = transfer.read_package(transfer.export_package(self.root, "library"))
        full = transfer.read_package(transfer.export_package(self.root))
        def no_model(*args):
            self.fail("机械合并或空库入库不应调用模型")
        plan = transfer.plan_import(local, library)
        self.assertFalse(plan.conflicts)
        self.assertEqual(plan.counts["new_sources"], 1)
        decisions, _ = transfer.assess_import(local, plan, no_model)
        result = transfer.import_package(local, plan, decisions)
        self.assertEqual(result["relations"], {"new": 1})
        plan = transfer.plan_import(local, full)
        self.assertFalse(plan.conflicts)
        self.assertEqual(plan.counts["new_active"], 0)
        self.assertEqual(plan.counts["new_projects"], 1)
        decisions, _ = transfer.assess_import(local, plan, no_model)
        transfer.import_package(local, plan, decisions)
        self.assertEqual(library_projects.read_selection(local, pid, run), verified)
        with closing(storage.open_library(local / "research.db")) as db:
            head = library_changes.head(db)
            imported, = storage.current_atoms(db)
        # The recorded table or paragraph travels with the atom through export and import.
        self.assertEqual(imported["source_block"], "line 1")
        for _ in range(2):
            plan = transfer.plan_import(local, full)
            self.assertFalse(plan.conflicts)
            self.assertEqual(plan.counts["new_versions"], 0)
            self.assertEqual(plan.counts["new_projects"], 0)
            decisions, _ = transfer.assess_import(local, plan, no_model)
            transfer.import_package(local, plan, decisions)
        with closing(storage.open_library(local / "research.db")) as db:
            self.assertEqual(library_changes.head(db), head)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_import_into_nonempty_library_assesses_only_new_atoms(self):
        local = self.root.parent / "local"
        accepted(local, "prior.txt", "机构A预计2026年石油GDP增长7.2%。".encode())
        package = transfer.read_package(transfer.export_package(self.root, "library"))
        plan = transfer.plan_import(local, package)
        self.assertFalse(plan.conflicts)
        calls = []
        def compare_new(prompt, payload):
            calls.append(payload)
            return compare(prompt, payload)
        decisions, _ = transfer.assess_import(local, plan, compare_new)
        self.assertEqual(len(decisions), 1)
        self.assertTrue(calls)
        self.assertEqual(len(plan.active), 1)
        result = transfer.import_package(local, plan, decisions)
        self.assertEqual(result["relations"], {"pending": 1})
        with closing(storage.open_library(local / "research.db")) as db:
            self.assertEqual(len(storage.current_atoms(db)), 2)

    def test_import_decodes_metadata_once_per_active_source_version(self):
        root = self.root.parent / "multi"
        accepted(root, content="机构A预计2026年石油GDP增长6.5%。\n机构A认为石油增产是增长动力。".encode())
        package = transfer.read_package(transfer.export_package(root, "library"))
        metadata, = [row["metadata"] for row in package.rows["source_versions"]]
        with patch.object(transfer, "object_json", wraps=transfer.object_json) as decode:
            plan = transfer.plan_import(self.root.parent / "local", package)
        self.assertFalse(plan.conflicts)
        self.assertGreater(len(plan.active), 1)
        self.assertEqual(sum(call.args == (metadata,) for call in decode.call_args_list), 1)
        source, = plan.entries.values()
        self.assertEqual(list(source["versions"].values()), [common.decode(metadata)])

    def test_duplicate_original_different_source_identity(self):
        local = self.root.parent / "local"
        accepted(local, "other.txt", extra=[("other-source.txt", "机构A预计2026年石油GDP增长7.2%。".encode())])
        library = transfer.read_package(transfer.export_package(self.root, "library"))
        plan = transfer.plan_import(local, library)
        self.assertFalse(plan.conflicts)
        self.assertEqual(plan.counts["duplicate_sources"], 1)
        self.assertEqual(plan.counts["new_versions"], 0)
        self.assertEqual(transfer.assess_import(local, plan), ({}, {}))
        with closing(storage.open_library(local / "research.db")) as db:
            before = library_changes.head(db)
        transfer.import_package(local, plan, {})
        with closing(storage.open_library(local / "research.db")) as db:
            self.assertEqual(library_changes.head(db), before)
        pid = library_projects.create(self.root, "研究项目", "石油GDP预测")
        library_projects.select(self.root, pid, {}, "确认范围", select_model)
        full = transfer.read_package(transfer.export_package(self.root))
        conflict = transfer.plan_import(local, full)
        self.assertTrue(conflict.conflicts)
        with self.assertRaises(ValueError):
            transfer.import_package(local, conflict, {})

    def test_duplicate_source_outside_project_scope_does_not_block_import(self):
        local = self.root.parent / "local"
        accepted(local, "other.txt", extra=[("other-source.txt", "机构A预计2026年石油GDP增长7.2%。".encode())])
        accepted(self.root, "new.txt", "机构B预计2026年石油GDP增长7.2%。".encode())
        with closing(storage.open_library(self.root / "research.db")) as db:
            path = next(atom["source"] for atom in storage.current_atoms(db) if "机构B" in atom["quote"])
        pid = library_projects.create(self.root, "研究项目", "石油GDP预测")
        run, verified = library_projects.select(self.root, pid, {"source": path}, "确认范围", select_model)
        package = transfer.read_package(transfer.export_package(self.root))
        plan = transfer.plan_import(local, package)
        self.assertFalse(plan.conflicts)
        self.assertEqual(plan.counts["duplicate_sources"], 1)
        self.assertEqual(plan.counts["new_projects"], 1)
        decisions, _ = transfer.assess_import(local, plan, compare)
        transfer.import_package(local, plan, decisions)
        self.assertEqual(library_projects.read_selection(local, pid, run), verified)

    def test_same_source_identity_keeps_local_metadata(self):
        local = self.root.parent / "local"
        accepted(local, "local-name.txt")
        package = transfer.read_package(transfer.export_package(self.root, "library"))
        with closing(storage.open_library(local / "research.db")) as db:
            before = library_changes.head(db)
            metadata = db.execute("SELECT metadata FROM source_versions").fetchone()[0]
        plan = transfer.plan_import(local, package)
        self.assertFalse(plan.conflicts)
        self.assertEqual(plan.counts["new_versions"], 0)
        transfer.import_package(local, plan, {})
        with closing(storage.open_library(local / "research.db")) as db:
            self.assertEqual(library_changes.head(db), before)
            self.assertEqual(db.execute("SELECT metadata FROM source_versions").fetchone()[0], metadata)

    def test_project_conflict_and_stale_plan_do_not_overwrite(self):
        pid = library_projects.create(self.root, "研究项目", "石油GDP预测")
        local = self.root.parent / "local"
        package = transfer.read_package(transfer.export_package(self.root))
        plan = transfer.plan_import(local, package)
        decisions, _ = transfer.assess_import(local, plan)
        library_projects.create(local, "本地项目", "本地问题")
        with self.assertRaisesRegex(ValueError, "已变化"):
            transfer.import_package(local, plan, decisions)
        plan = transfer.plan_import(local, package)
        decisions, _ = transfer.assess_import(local, plan)
        transfer.import_package(local, plan, decisions)
        with closing(storage.open_library(local / "research.db")) as db, storage.transaction(db):
            state = library_projects.read_state(db, pid)
            library_projects.save_state(db, pid, dict(state, revision=state["revision"] + 1))
        plan = transfer.plan_import(local, package)
        self.assertTrue(plan.conflicts)
        with self.assertRaises(ValueError):
            transfer.import_package(local, plan, {})

    def test_multiple_projects_compare_only_their_own_history(self):
        ids = [library_projects.create(self.root, f"研究{i}", "石油GDP预测") for i in range(3)]
        for pid in ids[:2]:
            library_projects.select(self.root, pid, {}, "确认范围", select_model)
        local = self.root.parent / "local"
        package = transfer.read_package(transfer.export_package(self.root))
        plan = transfer.plan_import(local, package)
        decisions, _ = transfer.assess_import(local, plan, compare)
        transfer.import_package(local, plan, decisions)
        retry = transfer.plan_import(local, package)
        self.assertFalse(retry.conflicts)
        self.assertEqual(retry.counts["duplicate_projects"], 3)
        self.assertTrue(all(not retry.rows[table] for table in transfer.PROJECT_TABLES))
        with closing(storage.open_library(local / "research.db")) as db, storage.transaction(db):
            state = library_projects.read_state(db, ids[1])
            library_projects.save_state(db, ids[1], dict(state, revision=state["revision"] + 1))
        retry = transfer.plan_import(local, package)
        self.assertEqual(retry.conflicts, (f"研究项目：{ids[1]} 与本地记录不同，不会覆盖。",))

    def test_failure_rolls_back_rows_and_new_artifacts(self):
        pid = library_projects.create(self.root, "研究项目", "石油GDP预测")
        library_projects.select(self.root, pid, {}, "确认范围", select_model)
        local = self.root.parent / "local"
        accepted(local, "prior.txt", "机构A预计2026年石油GDP增长7.2%。".encode())
        package = transfer.read_package(transfer.export_package(self.root))
        plan = transfer.plan_import(local, package)
        decisions, _ = transfer.assess_import(local, plan, compare)
        with closing(storage.open_library(local / "research.db")) as db:
            before = library_changes.head(db)
        with patch.object(transfer.library_increments, "save", side_effect=OSError("fixture failure")):
            with self.assertRaises(OSError):
                transfer.import_package(local, plan, decisions)
        with closing(storage.open_library(local / "research.db")) as db:
            self.assertEqual(library_changes.head(db), before)
            self.assertEqual(len(storage.current_atoms(db)), 1)
            self.assertEqual(library_projects.list_projects(db), [])
        self.assertFalse(any((local / "artifacts").glob("*")))

    def test_verification_events_survive_transfer_with_local_order(self):
        accepted(self.root, "other.txt", "机构B预计2026年石油GDP增长7.2%。".encode())
        with closing(storage.open_library(self.root / "research.db")) as db:
            versions = [row[0] for row in db.execute("SELECT hash FROM atom_versions ORDER BY hash")]
            event = library_admin.record_verification(db, versions[0], "contradicted", [], [versions[1]], "预测有差异")
            library_admin.record_origin(db, versions, "共同来源", "研究者确认同源")
            context = library_admin.verification_context(db, versions)
            events = db.execute("SELECT id,payload FROM verification_events ORDER BY seq").fetchall()
            self.assertIn(event["id"], {row[0] for row in events})
        local = self.root.parent / "local"
        package = transfer.read_package(transfer.export_package(self.root, "library"))
        with patch.object(transfer, "object_json", wraps=transfer.object_json) as decode:
            transfer.validate_records(package.rows)
        for row in package.rows["source_versions"]:
            self.assertEqual(sum(call.args == (row["metadata"],) for call in decode.call_args_list), 1)
        plan = transfer.plan_import(local, package)
        self.assertFalse(plan.conflicts)
        decisions, _ = transfer.assess_import(local, plan, compare)
        transfer.import_package(local, plan, decisions)
        with closing(storage.open_library(local / "research.db")) as db:
            self.assertEqual(db.execute("SELECT id,payload FROM verification_events ORDER BY seq").fetchall(), events)
            self.assertEqual(library_admin.verification_context(db, versions), context)
        retry = transfer.plan_import(local, package)
        self.assertFalse(retry.conflicts)
        self.assertFalse(retry.rows["verification_events"])

    def test_rehashed_verification_without_support_is_rejected(self):
        with closing(storage.open_library(self.root / "research.db")) as db:
            version, = db.execute("SELECT version_hash FROM atoms").fetchone()
            library_admin.record_verification(db, version, "unverified", [], [], "尚未核验")
        data = transfer.export_package(self.root, "library")
        def tamper(files):
            rows = common.decode(files["library.json"])
            row = rows["verification_events"][0]
            event = common.decode(row["payload"])
            event["status"] = "verified"
            event.pop("id")
            event["id"] = "V" + common.key(event)[:24]
            row["id"] = event["id"]
            row["payload"] = storage.encode(event)
            rows["verification_targets"][0]["event_id"] = event["id"]
            update_file(files, "library.json", rows)
        with self.assertRaisesRegex(ValueError, "requires supporting evidence"):
            transfer.read_package(repack(data, tamper))

    def test_divergent_verification_does_not_replace_local_judgement(self):
        local = self.root.parent / "local"
        initial = transfer.read_package(transfer.export_package(self.root, "library"))
        plan = transfer.plan_import(local, initial)
        decisions, _ = transfer.assess_import(local, plan)
        transfer.import_package(local, plan, decisions)
        with closing(storage.open_library(self.root / "research.db")) as db:
            version, = db.execute("SELECT version_hash FROM atoms").fetchone()
            library_admin.record_verification(db, version, "unverified", [], [], "线上较早判断")
        with closing(storage.open_library(local / "research.db")) as db:
            library_admin.record_verification(db, version, "unverified", [], [], "本地最新判断")
            before = library_admin.verification_context(db, [version])
            head = library_changes.head(db)
        package = transfer.read_package(transfer.export_package(self.root, "library"))
        plan = transfer.plan_import(local, package)
        self.assertTrue(any("核验历史冲突" in message for message in plan.conflicts))
        with self.assertRaises(ValueError):
            transfer.import_package(local, plan, {})
        with closing(storage.open_library(local / "research.db")) as db:
            self.assertEqual(library_admin.verification_context(db, [version]), before)
            self.assertEqual(library_changes.head(db), head)

    def test_existing_object_checked_again_before_import_commit(self):
        pid = library_projects.create(self.root, "研究项目", "石油GDP预测")
        library_projects.select(self.root, pid, {}, "确认范围", select_model)
        package = transfer.read_package(transfer.export_package(self.root))
        local = self.root.parent / "local"
        name, raw = next(iter(package.objects.items()))
        common.atomic(local / name, raw)
        plan = transfer.plan_import(local, package)
        self.assertFalse(plan.conflicts)
        decisions, _ = transfer.assess_import(local, plan)
        (local / name).write_bytes(b"corrupted after preflight")
        with self.assertRaisesRegex(ValueError, "成果对象已变化"):
            transfer.import_package(local, plan, decisions)
        with closing(storage.open_library(local / "research.db")) as db:
            self.assertEqual(library_changes.head(db), (0, library_changes.GENESIS))
            self.assertEqual(library_projects.list_projects(db), [])

    def test_import_does_not_revive_locally_withdrawn_evidence(self):
        local = self.root.parent / "local"
        package = transfer.read_package(transfer.export_package(self.root, "library"))
        plan = transfer.plan_import(local, package)
        decisions, _ = transfer.assess_import(local, plan)
        transfer.import_package(local, plan, decisions)
        with closing(storage.open_library(local / "research.db")) as db:
            version, = db.execute("SELECT version_hash FROM atoms").fetchone()
            library_admin.withdraw_atom(db, version, "本地撤回")
        plan = transfer.plan_import(local, package)
        self.assertTrue(plan.conflicts)
        with self.assertRaises(ValueError):
            transfer.import_package(local, plan, {})
        with closing(storage.open_library(local / "research.db")) as db:
            self.assertFalse(storage.current_atoms(db))
