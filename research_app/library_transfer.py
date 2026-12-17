"""Portable accepted research data. No database pages, credentials or remote sync."""
from contextlib import closing
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
import re
import sqlite3
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

from research_app import library_artifacts, library_changes, library_projects, projects, storage
from research_core import analyze, common, document, increments, information, validate

FORMAT = "jinxuan-transfer"
VERSION = 1
MAX_BYTES = 200 * 1024 * 1024
MAX_FILES = 20000
LIBRARY_TABLES = ("sources", "source_versions", "atom_versions", "atoms", "increments",
                  "verification_events", "verification_targets", "atom_revisions")
PROJECT_TABLES = ("projects", "project_states", "project_files", "selection_runs", "selections")
STABLE_PHASES = {"new", "evidence_review", "published", "analysis_published"}
RUN = re.compile(r"[A-Za-z0-9_-]{1,80}")
HEX = re.compile(r"[0-9a-f]{64}")
OBJECT = re.compile(r"artifacts/[0-9a-f]{64}")
SECRET_FIELDS = {"api_key", "deepseek_api_key", "credential_secret", "password",
                 "github_token", "research_data_token", "access_token", "refresh_token"}


@dataclass(frozen=True)
class Package:
    scope: str
    rows: dict
    objects: dict
    checksum: str


def require(condition, message):
    if not condition:
        raise ValueError(message)


def table_rows(db, table):
    keys, columns = library_changes.TABLES[table]
    return [dict(zip(columns, row)) for row in db.execute(
        f"SELECT {','.join(columns)} FROM {table} ORDER BY {','.join(keys)}")]


def object_json(raw):
    value = common.decode(raw)
    require(isinstance(value, dict), "研究数据 JSON 必须为对象。")
    return value


def secret_free(value):
    if isinstance(value, dict):
        require(not SECRET_FIELDS.intersection(k.lower() for k in value), "项目状态含凭据字段。")
        for child in value.values():
            secret_free(child)
    elif isinstance(value, list):
        for child in value:
            secret_free(child)


def project_runs(rows):
    """Only immutable, completed publications are part of a transferable project."""
    project_ids = {row["id"]: row for row in rows["projects"]}
    states = {row["project_id"]: object_json(row["payload"]) for row in rows["project_states"]}
    require(project_ids.keys() == states.keys(), "项目与状态记录不匹配。")
    expected = {}
    kinds = {}
    selections = {(row["project_id"], row["run_id"]) for row in rows["selection_runs"]}

    def add(pid, run, kind, names):
        require(pid in project_ids and isinstance(run, str) and RUN.fullmatch(run),
                "无效项目成果标识。")
        require((pid, run) not in kinds, "成果运行标识重复。")
        kinds[pid, run] = kind
        for name in names:
            expected[pid, f"output/{run}/{name}"] = kind

    for pid, run in sorted(selections):
        add(pid, run, "selection", ("audit.json", "plan.json", "evidence.jsonl", "report.html"))
    for pid, state in states.items():
        item = project_ids[pid]
        require(projects.UUID.fullmatch(pid) and state.get("shared_library") is True
                and state.get("name") == item["name"] and state.get("objective") == item["objective"]
                and type(state.get("revision")) is int and state["revision"] >= 0,
                "无效研究项目状态。")
        require(state.get("phase") in STABLE_PHASES, "请完成或结束待处理的研究任务，再导出完整工作区。")
        require(state.get("provider") in projects.AI_PROVIDERS, "无效 AI 服务。")
        projects.resolve_ai_settings(state["provider"], state.get("ai_settings"))
        secret_free(state)
        require(isinstance(state.get("history"), list) and isinstance(state.get("analysis_history"), list),
                "无效研究成果历史。")
        for field in ("catalog_run", "retrieve_run"):
            if state.get(field):
                require((pid, state[field]) in selections, "项目引用缺少选证成果。")
        for history in state["history"]:
            require((pid, history["retrieve_run"]) in selections, "综合成果缺少冻结证据。")
            add(pid, history["synth_run"], "synthesis", ("synthesis.json", "synthesis.md", "synthesis.html"))
        for history in state["analysis_history"]:
            add(pid, history["run"], "analysis", ("analysis.json", "analysis.md", "analysis.html"))
        if state["phase"] == "published":
            require(kinds.get((pid, state.get("synth_run"))) == "synthesis", "缺少已交付综合成果。")
        if state["phase"] == "analysis_published":
            require(kinds.get((pid, state.get("analysis_run"))) == "analysis", "缺少已交付情报成果。")
    return expected, kinds


def row_index(rows):
    indexes = {}
    for table, records in rows.items():
        keys, columns = library_changes.TABLES[table]
        require(isinstance(records, list), "无效数据表：" + table)
        index = {}
        for row in records:
            require(isinstance(row, dict) and set(row) == set(columns)
                    and all(value is None or isinstance(value, str) for value in row.values())
                    and all(isinstance(row[key], str) and row[key] for key in keys),
                    "无效数据记录：" + table)
            identity = tuple(row[key] for key in keys)
            require(identity not in index, "重复数据记录：" + table)
            index[identity] = row
        indexes[table] = index
    return indexes


def validate_records(rows):
    """Validate accepted identities and non-SQL references before using any package."""
    index = row_index(rows)
    sources = index["source_versions"]
    atoms = {}
    evidence_versions = {}
    for (digest,), row in sources.items():
        path = row["path"]
        require(isinstance(path, str) and path.startswith("sources/")
                and "\\" not in path and PurePosixPath(path).as_posix() == path
                and ".." not in PurePosixPath(path).parts
                and row["source_id"] == information.source_id(path)
                and re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "来源标识或哈希不匹配。")
        metadata = object_json(row["metadata"])
        profile = metadata.get("acceptance", {}).get("profile", {})
        require(profile.get("source") == path and profile.get("status") in {"passed", "provisional"},
                "来源缺少正式验收记录。")
    for (version,), row in index["atom_versions"].items():
        atom = object_json(row["payload"])
        source = sources.get((row["source_hash"],))
        require(source is not None and atom.get("source_hash") == row["source_hash"]
                and atom.get("source_id") == source["source_id"] and atom.get("source") == source["path"]
                and atom.get("claim_id") == row["claim_id"]
                and re.fullmatch(r"C[0-9a-f]{24}", row["claim_id"])
                and atom.get("id") == validate.evidence_id(atom)
                and not validate.check_classification(atom)
                and storage.atom_version(row["source_hash"], atom) == version,
                "原子信息身份、分类或版本哈希不匹配。")
        atoms[version] = atom
        evidence_versions[atom["id"], information.evidence_version(atom)] = version
    for row in rows["increments"]:
        delta = object_json(row["payload"])
        target = atoms.get(row["target_hash"])
        require(target is not None and delta.get("evidence_hash") == information.evidence_version(target)
                and delta.get("relation") in increments.LABELS and isinstance(delta.get("related_ids"), list),
                "无效信息增量记录。")
        for ref in delta["related_ids"]:
            other = atoms.get(ref["version_hash"])
            require(other is not None and ref["evidence_id"] == other["id"], "增量关系引用缺失。")
    prior = set()
    targets = {}
    for row in rows["verification_targets"]:
        targets.setdefault(row["event_id"], set()).add(row["version_hash"])
    for row in sorted(rows["verification_events"], key=lambda r: r["seq"]):
        event = object_json(row["payload"])
        require(event.get("id") == row["id"] == "V" + common.key(
                    {k: v for k, v in event.items() if k != "id"})[:24]
                and event.get("kind") in {"verification", "origin"}
                and (event.get("previous") is None or event["previous"] in prior)
                and (event.get("supersedes") is None or event["supersedes"] in prior),
                "无效核验事件或前序引用。")
        if event["kind"] == "verification":
            own = {event["evidence_id"]: event["evidence_hash"]}
            refs = own | event["supporting_evidence"] | event["contradicting_evidence"]
            require(event.get("status") in information.STATUSES, "无效核验状态。")
        else:
            own = refs = event["evidence"]
        require(all((eid, version) in evidence_versions for eid, version in refs.items())
                and targets.get(row["id"], set()) == {evidence_versions[eid, version]
                                                       for eid, version in own.items()},
                "核验事件引用缺失。")
        prior.add(row["id"])
    return index


def insert_rows(db, rows):
    """Insert a verified, disjoint snapshot using the current schema and transaction."""
    storage.require_transaction(db)
    for table in (*LIBRARY_TABLES, *PROJECT_TABLES):
        _, columns = library_changes.TABLES[table]
        sql = f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
        for row in rows[table]:
            values = [row[key] for key in columns]
            if table == "sources":
                values[1] = None  # circular source/current version FK
            db.execute(sql, values)
        if table == "source_versions":
            db.executemany("UPDATE sources SET current_hash=? WHERE id=? AND current_hash IS NOT ?",
                           [(row["current_hash"], row["id"], row["current_hash"]) for row in rows["sources"]])


def verify_publications(package):
    """Reuse existing publication validators in a disposable workspace."""
    expected, kinds = project_runs(package.rows)
    refs = {(row["project_id"], row["path"]): row["hash"] for row in package.rows["project_files"]}
    require(refs.keys() == expected.keys(), "研究成果文件清单不完整或包含无关文件。")
    require(set(package.objects) == {library_artifacts.object_path(digest) for digest in refs.values()},
            "研究成果对象清单不匹配。")
    with TemporaryDirectory(prefix="jinxuan-transfer-check-") as tmp:
        root = Path(tmp)
        with closing(storage.open_library(root / "research.db")) as db, storage.transaction(db):
            insert_rows(db, package.rows)
            require(db.execute("PRAGMA foreign_key_check").fetchone() is None, "数据引用不完整。")
        for name, raw in package.objects.items():
            common.atomic(root / name, raw)
        for pid in {row["id"] for row in package.rows["projects"]}:
            folder = library_projects.folder_for(root, pid)
            state = library_projects.restore_project(root, pid)
            for (owner, run), kind in kinds.items():
                if owner != pid or kind != "selection":
                    continue
                plan, _, _, _ = library_projects.read_selection(root, pid, run)
                candidates = library_projects.reviewed_candidates(root, plan)
                require(all(eid == atom["id"] for eid, atom in candidates.items()), "冻结候选证据不匹配。")
            for history in state["history"]:
                result = document._reuse(folder, history["retrieve_run"], history["synth_run"],
                                         history["task"], historical=True)
                require(result["status"] in {"passed", "provisional"}, "综合成果验收无效。")
            for history in state["analysis_history"]:
                require(analyze.verify(folder, history["run"])["status"] in {"passed", "provisional"},
                        "情报成果验收无效。")


def export_package(root, scope="workspace"):
    require(scope in {"library", "workspace"}, "未知导出范围。")
    root = Path(root)
    with closing(storage.open_library(root / "research.db")) as db:
        db.execute("BEGIN")
        rows = {table: table_rows(db, table) if table in LIBRARY_TABLES or scope == "workspace" else []
                for table in (*LIBRARY_TABLES, *PROJECT_TABLES)}
        expected, _ = project_runs(rows)
        rows["project_files"] = [row for row in rows["project_files"]
                                 if (row["project_id"], row["path"]) in expected]
        require({(row["project_id"], row["path"]) for row in rows["project_files"]} == expected.keys(),
                "已验收研究成果文件缺失。")
        require(rows["sources"] or rows["projects"], "没有可导出的已提交研究数据。")
        validate_records(rows)
        files = {"library.json": common.canonical({k: rows[k] for k in LIBRARY_TABLES}),
                 "projects.json": common.canonical({k: rows[k] for k in PROJECT_TABLES})}
        for digest in sorted({row["hash"] for row in rows["project_files"]}):
            name = library_artifacts.object_path(digest)
            raw = common.read_bytes(root / name)
            require(common.digest(raw) == digest, "研究成果对象损坏。")
            files[name] = raw
        db.commit()
    require(len(files) + 1 <= MAX_FILES and sum(map(len, files.values())) <= MAX_BYTES,
            "研究数据包超过大小限制。")
    manifest = {"format": FORMAT, "version": VERSION, "library_schema": library_changes.SCHEMA_VERSION,
                "scope": scope, "files": {name: {"sha256": common.digest(raw)[7:], "size": len(raw)}
                                         for name, raw in files.items()}}
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", common.canonical(manifest))
        for name, raw in sorted(files.items()):
            archive.writestr(name, raw)
    return buffer.getvalue()


def read_package(data):
    """Accept only the current portable format; never extract a user-controlled path."""
    require(isinstance(data, bytes) and len(data) <= MAX_BYTES, "研究数据包超过大小限制。")
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            names = {entry.filename for entry in entries}
            require(len(entries) == len(names) <= MAX_FILES
                    and sum(entry.file_size for entry in entries) <= MAX_BYTES,
                    "压缩包包含重复条目或超过大小限制。")
            required = {"manifest.json", "library.json", "projects.json"}
            require(required <= names and all(OBJECT.fullmatch(name) for name in names - required)
                    and all(not entry.is_dir() and not entry.flag_bits & 1
                            and (entry.external_attr >> 16) & 0o170000 in (0, 0o100000)
                            for entry in entries), "研究数据包包含非法文件。")
            manifest = object_json(archive.read("manifest.json"))
            require(set(manifest) == {"format", "version", "library_schema", "scope", "files"}
                    and manifest["format"] == FORMAT and type(manifest["version"]) is int
                    and manifest["version"] == VERSION and type(manifest["library_schema"]) is int
                    and manifest["library_schema"] == library_changes.SCHEMA_VERSION
                    and manifest["scope"] in {"library", "workspace"}
                    and isinstance(manifest["files"], dict)
                    and set(manifest["files"]) == names - {"manifest.json"}, "不支持的研究数据格式或清单。")
            files = {}
            for name, entry in manifest["files"].items():
                require(isinstance(entry, dict) and set(entry) == {"sha256", "size"}
                        and isinstance(entry["sha256"], str) and HEX.fullmatch(entry["sha256"])
                        and type(entry["size"]) is int and entry["size"] == archive.getinfo(name).file_size,
                        "研究数据文件清单无效。")
                raw = archive.read(name)
                require(common.digest(raw)[7:] == entry["sha256"]
                        and (not OBJECT.fullmatch(name) or name == "artifacts/" + entry["sha256"]),
                        "研究数据文件哈希不匹配。")
                files[name] = raw
    except (BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ValueError("无法读取研究数据压缩包。") from exc
    library, project = object_json(files.pop("library.json")), object_json(files.pop("projects.json"))
    require(set(library) == set(LIBRARY_TABLES) and set(project) == set(PROJECT_TABLES),
            "研究数据表结构不匹配。")
    rows = library | project
    require(manifest["scope"] == "workspace" or not any(project.values()), "资料包不能包含研究项目。")
    require(rows["sources"] or rows["projects"], "研究数据包为空。")
    package = Package(manifest["scope"], rows, files, common.digest(data))
    try:
        validate_records(rows)
        verify_publications(package)
    except (KeyError, TypeError, AttributeError, IndexError, sqlite3.Error, OSError) as exc:
        raise ValueError("研究数据记录或引用无效。") from exc
    return package
