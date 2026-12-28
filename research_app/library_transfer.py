"""Portable accepted research data. No database pages, credentials or remote sync."""
from contextlib import closing
from dataclasses import dataclass
from collections import Counter, defaultdict
from io import BytesIO
from pathlib import Path, PurePosixPath
import re
import sqlite3
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

from research_app import library_artifacts, library_changes, library_increments, library_projects, projects, storage
from research_core import analyze, common, document, increments, information, retrieve, selection, validate

FORMAT = "jinxuan-transfer"
VERSION = 1
LIBRARY_SCHEMA = 2  # Business record schema, independent of SQLite's internal revision table.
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


def require(condition, message):
    if not condition:
        raise ValueError(message)


def table_rows(db, table, *, field=None, values=()):
    keys, columns = library_changes.TABLES[table]
    order = "project_id,rowid" if table == "selection_runs" else "seq" if table == "verification_events" else ",".join(keys)
    sql = f"SELECT {','.join(columns)} FROM {table}"
    args = ()
    if field is not None:
        require(field in columns, "invalid transfer lookup")
        if not values:
            return []
        sql += f" WHERE {field} IN (SELECT value FROM json_each(?))"
        args = (storage.encode(list(values)),)
    return [dict(zip(columns, row)) for row in db.execute(sql + " ORDER BY " + order, args)]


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
    require(all((row["project_id"], row["run_id"]) in selections for row in rows["selections"]),
            "冻结证据缺少选证运行。")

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
            names = ["synthesis.json", "synthesis.md", "synthesis.html"]
            if 'duplicate_notices_hash' in history['audit']:
                names.append('duplicate-notices.md')
            add(pid, history["synth_run"], "synthesis", names)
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
    body_hashes = {}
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
        body_hashes[digest] = metadata.get("body_hash")
        profile = metadata.get("acceptance", {}).get("profile", {})
        acceptance = metadata["acceptance"]
        require(profile.get("source") == path and profile.get("status") in {"passed", "provisional"}
                and common.nonempty(acceptance.get("run"))
                and all(isinstance(acceptance.get(key), str) and re.fullmatch(r"sha256:[0-9a-f]{64}", acceptance[key])
                        for key in ("audit_hash", "parse_checksum")),
                "来源缺少正式验收记录。")
    for (version,), row in index["atom_versions"].items():
        atom = object_json(row["payload"])
        source = sources.get((row["source_hash"],))
        require(source is not None and atom.get("source_hash") == row["source_hash"]
                and atom.get("source_id") == source["source_id"] and atom.get("source") == source["path"]
                and atom.get("claim_id") == row["claim_id"]
                and re.fullmatch(r"C[0-9a-f]{24}", row["claim_id"])
                and atom.get("id") == validate.evidence_id(atom)
                and information.IDENTITY_FIELDS <= atom.keys()
                and (atom["origin_id"] is None or re.fullmatch(r"O[0-9a-f]{24}", atom["origin_id"]))
                and not validate.retained_field_issues(atom)
                and all(common.nonempty(atom.get(key)) for key in ("chunk_id", "location", "quote"))
                and type(atom.get("quote_start")) is int and atom["quote_start"] >= 0
                and storage.atom_version(row["source_hash"], atom) == version,
                "原子信息身份、分类或版本哈希不匹配。")
        # Verify the retained quotation span and numeric bounds, not the unavailable original.
        literal = atom.get("value_literal")
        if atom["value"] is not None or literal is not None or atom.get("value_start") is not None:
            require(common.nonempty(literal) and type(atom.get("value_start")) is int,
                    "原子信息数值定位无效。")
            start = atom["value_start"] - atom["quote_start"]
            require(start >= 0 and atom["quote"][start:start+len(literal)] == literal,
                    "原子信息数值与保留引文不匹配。")
        if atom["value"] is not None:
            require({k: atom.get(k) for k in ("value_min", "value_max")} == validate.value_bounds(atom["value"]),
                    "原子信息数值边界不匹配。")
        else:
            require("value_min" not in atom and "value_max" not in atom, "原子信息数值边界无效。")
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
    events_by_version = {}
    targets = {}
    for row in rows["verification_targets"]:
        targets.setdefault(row["event_id"], set()).add(row["version_hash"])
    for row in sorted(rows["verification_events"], key=lambda r: r["seq"]):
        event = object_json(row["payload"])
        require(isinstance(row["seq"], str) and re.fullmatch(r"[0-9]{20}", row["seq"]) and int(row["seq"]) > 0,
                "无效核验事件顺序。")
        require(event.get("id") == row["id"] == "V" + common.key(
                    {k: v for k, v in event.items() if k != "id"})[:24]
                and event.get("kind") in {"verification", "origin"}
                and (event.get("previous") is None or event["previous"] in prior)
                and (event.get("supersedes") is None or event["supersedes"] in prior),
                "无效核验事件或前序引用。")
        own, refs = event_references(event)
        require(all((eid, version) in evidence_versions for eid, version in refs.items())
                and targets.get(row["id"], set()) == {evidence_versions[eid, version]
                                                       for eid, version in own.items()},
                "核验事件引用缺失。")
        referenced = {eid: atoms[evidence_versions[eid, version]] for eid, version in refs.items()}
        context = {}
        for eid, version in refs.items():
            context.update(events_by_version.get(evidence_versions[eid, version], {}))
        records = [context[seq] for seq in sorted(context)]
        if event["kind"] == "verification":
            expected = information.verification_event(referenced, records, event["evidence_id"], event["status"],
                        list(event["supporting_evidence"]), list(event["contradicting_evidence"]), event["reason"])
            if event["status"] != "unverified":
                target = referenced[event["evidence_id"]]
                body = body_hashes[target["source_hash"]]
                relevant = event["contradicting_evidence"] if event["status"] == "contradicted" else event["supporting_evidence"]
                require(not body or all(body != body_hashes[referenced[eid]["source_hash"]]
                                        for eid in relevant), "核验不能以复制的同源文本作为佐证。")
        else:
            expected = information.origin_event(referenced, records, list(event["evidence"]),
                                                event["origin_reference"], event["reason"])
        require(all(event.get(key) == value for key, value in expected.items()), "核验事件业务字段不一致。")
        for version in targets[row["id"]]:
            events_by_version.setdefault(version, {})[row["seq"]] = event
        prior.add(row["id"])
    for row in rows["atom_revisions"]:
        previous, current = atoms.get(row["old_hash"]), atoms.get(row["new_hash"])
        require(previous is not None and (row["new_hash"] is None or (
                    current is not None and previous["claim_id"] == current["claim_id"]))
                and common.nonempty(row["reason"]), "无效证据修订记录。")
    return index


def event_references(event):
    if event["kind"] == "verification":
        own = {event["evidence_id"]: event["evidence_hash"]}
        require(event.get("status") in information.STATUSES, "无效核验状态。")
        return own, own | event["supporting_evidence"] | event["contradicting_evidence"]
    return event["evidence"], event["evidence"]


def insert_rows(db, rows):
    """Insert a verified, disjoint snapshot using the current schema and transaction."""
    storage.require_transaction(db)
    for table in (*LIBRARY_TABLES, *PROJECT_TABLES):
        _, columns = library_changes.TABLES[table]
        sql = f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
        # Source current_hash is set after inserting its version (circular FK).
        db.executemany(sql, ([None if table == "sources" and key == "current_hash" else row[key]
                              for key in columns] for row in rows[table]))
        if table == "source_versions":
            db.executemany("UPDATE sources SET current_hash=? WHERE id=? AND current_hash IS NOT ?",
                           [(row["current_hash"], row["id"], row["current_hash"]) for row in rows["sources"]])


def verify_publications(package, *, check_database=True):
    """Validate imported relational records and the original published bytes."""
    rows = package.rows
    expected, kinds = project_runs(rows)
    refs = {(row["project_id"], row["path"]): row["hash"] for row in rows["project_files"]}
    require(refs.keys() == expected.keys(), "研究成果文件清单不完整或包含无关文件。")
    require(set(package.objects) == {library_artifacts.object_path(digest) for digest in refs.values()},
            "研究成果对象清单不匹配。")
    if not check_database and not rows["projects"]:
        return
    with TemporaryDirectory(prefix="jinxuan-transfer-check-") as tmp:
        root = Path(tmp)
        # Export rows already came from an FK-enforced committed SQLite snapshot.
        # Only an untrusted import needs a temporary relational constraint check.
        if check_database:
            with closing(storage.open_library(root / "research.db")) as db, storage.transaction(db):
                insert_rows(db, rows)
                require(db.execute("PRAGMA foreign_key_check").fetchone() is None, "数据引用不完整。")
        if not rows["projects"]:
            return
        payloads = {row["hash"]: row["payload"] for row in rows["atom_versions"]}
        audits = {(row["project_id"], row["run_id"]): row["audit_hash"] for row in rows["selection_runs"]}
        selected = {}
        for row in rows["selections"]:
            selected.setdefault((row["project_id"], row["run_id"]), set()).add(row["version_hash"])
        for (pid, path), digest in refs.items():
            common.atomic(root / pid / path, package.objects[library_artifacts.object_path(digest)])
        for row in rows["project_states"]:
            pid, state = row["project_id"], object_json(row["payload"])
            folder = root / pid
            for (owner, run), kind in kinds.items():
                if owner != pid or kind != "selection":
                    continue
                verified = library_projects.check_selection_references(
                    retrieve.read_publication(folder, run), audits[pid, run], selected.get((pid, run), set()))
                plan, _, chosen, _ = verified
                candidates = {eid: object_json(payloads[version])
                              for eid, version in plan["candidate_versions"].items()}
                require(all(eid == atom["id"] for eid, atom in candidates.items()), "冻结候选证据不匹配。")
                candidates = dict(sorted(candidates.items(), key=lambda pair: pair[1]["claim_id"]))
                require(selection.render(plan["selection"], chosen, candidates) ==
                        common.read_bytes(folder / "output" / run / "report.html"),
                        "检索报告内容与冻结证据不一致。")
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
        require(sum(len(value.encode("utf-8")) for records in rows.values() for row in records
                    for value in row.values() if value is not None) <= MAX_BYTES,
                "研究数据包超过大小限制。")
        validate_records(rows)
        files = {"library.json": common.canonical({k: rows[k] for k in LIBRARY_TABLES}),
                 "projects.json": common.canonical({k: rows[k] for k in PROJECT_TABLES})}
        total = sum(map(len, files.values()))
        digests = sorted({row["hash"] for row in rows["project_files"]})
        require(len(digests) + 3 <= MAX_FILES and total <= MAX_BYTES, "研究数据包超过大小限制。")
        for digest in digests:
            name = library_artifacts.object_path(digest)
            path = common.safe_path(root / name)
            require(path.stat().st_size <= MAX_BYTES - total, "研究数据包超过大小限制。")
            raw = common.read_bytes(path)
            total += len(raw)
            require(total <= MAX_BYTES, "研究数据包超过大小限制。")
            require(common.digest(raw) == digest, "研究成果对象损坏。")
            files[name] = raw
        db.commit()
    if rows["projects"]:
        verify_publications(Package(scope, rows, {name: raw for name, raw in files.items()
                                                 if OBJECT.fullmatch(name)}), check_database=False)
    manifest = {"format": FORMAT, "version": VERSION, "library_schema": LIBRARY_SCHEMA,
                "scope": scope, "files": {name: {"sha256": name[10:] if OBJECT.fullmatch(name) else common.digest(raw)[7:],
                                               "size": len(raw)} for name, raw in files.items()}}
    manifest_data = common.canonical(manifest)
    require(sum(map(len, files.values())) + len(manifest_data) <= MAX_BYTES, "研究数据包超过大小限制。")
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", manifest_data)
        for name, raw in sorted(files.items()):
            archive.writestr(name, raw)
    require(buffer.tell() <= MAX_BYTES, "研究数据包超过大小限制。")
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
                    and manifest["library_schema"] == LIBRARY_SCHEMA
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
    except (BadZipFile, RuntimeError, NotImplementedError, TypeError, KeyError, OSError) as exc:
        raise ValueError("无法读取研究数据压缩包。") from exc
    library, project = object_json(files.pop("library.json")), object_json(files.pop("projects.json"))
    require(set(library) == set(LIBRARY_TABLES) and set(project) == set(PROJECT_TABLES),
            "研究数据表结构不匹配。")
    rows = library | project
    require(manifest["scope"] == "workspace" or not any(project.values()), "资料包不能包含研究项目。")
    require(rows["sources"] or rows["projects"], "研究数据包为空。")
    package = Package(manifest["scope"], rows, files)
    try:
        validate_records(rows)
        verify_publications(package)
    except (KeyError, TypeError, AttributeError, IndexError, sqlite3.Error, OSError) as exc:
        raise ValueError("研究数据记录或引用无效。") from exc
    return package



@dataclass(frozen=True)
class ImportPlan:
    head: tuple
    rows: dict
    active: dict
    entries: dict
    objects: dict
    counts: dict
    conflicts: tuple


def local_matches(db, rows):
    """Fetch only matching identities, not an entire existing research corpus."""
    related = {}
    def lookup(table, field, values):
        return table_rows(db, table, field=field, values=set(values))

    source_ids = [row["id"] for row in rows["sources"]]
    source_hashes = [row["hash"] for row in rows["source_versions"]]
    source_paths = [row["path"] for row in rows["source_versions"]]
    claims = [row["claim_id"] for row in rows["atom_versions"]]
    versions = [row["hash"] for row in rows["atom_versions"]]
    events = [row["id"] for row in rows["verification_events"]]
    pids = [row["id"] for row in rows["projects"]]
    related["sources"] = lookup("sources", "id", source_ids)
    related["source_versions"] = list({row["hash"]: row for row in
        lookup("source_versions", "hash", source_hashes) + lookup("source_versions", "path", source_paths)}.values())
    related["atom_versions"] = lookup("atom_versions", "claim_id", claims)
    related["atoms"] = lookup("atoms", "claim_id", claims)
    related["increments"] = lookup("increments", "target_hash", versions)
    related["verification_events"] = lookup("verification_events", "id", events)
    related["verification_targets"] = lookup("verification_targets", "event_id", events)
    related["atom_revisions"] = lookup("atom_revisions", "id", [row["id"] for row in rows["atom_revisions"]])
    for table in PROJECT_TABLES:
        related[table] = lookup(table, "id" if table == "projects" else "project_id", pids)
    return related


def plan_import(root, package):
    """Prepare additive writes against a fixed local head. Never update existing records."""
    root = Path(root)
    incoming = package.rows
    additions = {table: [] for table in (*LIBRARY_TABLES, *PROJECT_TABLES)}
    conflicts = []
    skipped_sources = set()
    skipped_dependencies = 0
    with closing(storage.open_library(root / "research.db")) as db:
        db.execute("BEGIN")
        head = library_changes.head(db)
        matching = local_matches(db, incoming)
        last_seq = int(db.execute("SELECT coalesce(max(seq),'0') FROM verification_events").fetchone()[0])
        # A destination-only judgement may concern the same evidence even when
        # its immutable event ID differs from every event in the package.
        local_only_refs = set()
        if incoming["verification_events"]:
            incoming_ids = {row["id"] for row in incoming["verification_events"]}
            for event_id, payload in db.execute("SELECT id,payload FROM verification_events"):
                if event_id not in incoming_ids:
                    _, refs = event_references(object_json(payload))
                    local_only_refs.update(refs.items())
        db.commit()
    local = row_index(matching)
    incoming_index = row_index(incoming)

    def conflict(table, identity):
        conflicts.append(f"{table}：{identity} 与本地记录不同，不会覆盖。")

    def add(table, row):
        keys, _ = library_changes.TABLES[table]
        identity = tuple(row[key] for key in keys)
        old = local[table].get(identity)
        if old is None:
            additions[table].append(row)
        elif old != row:
            conflict(table, identity[0])

    # Same original bytes can have a different scoped path/identity online.
    for row in incoming["source_versions"]:
        existing = local["source_versions"].get((row["hash"],))
        if existing and (existing["source_id"], existing["path"]) != (row["source_id"], row["path"]):
            skipped_sources.add(row["source_id"])
    local_paths = {row["path"]: row["hash"] for row in matching["source_versions"]}
    for row in incoming["sources"]:
        if row["id"] not in skipped_sources:
            add("sources", row)
    skipped_hashes = {row["hash"] for row in incoming["source_versions"] if row["source_id"] in skipped_sources}
    for row in incoming["source_versions"]:
        if row["hash"] in skipped_hashes:
            continue
        if row["path"] in local_paths and local_paths[row["path"]] != row["hash"]:
            conflict("source_versions", row["path"])
        elif (row["hash"],) not in local["source_versions"]:
            add("source_versions", row)
        # Identical source bytes and identity: keep destination bibliography/metadata.

    skipped_versions = {row["hash"] for row in incoming["atom_versions"] if row["source_hash"] in skipped_hashes}
    if skipped_versions:
        for row in incoming["project_files"]:
            if not row["path"].endswith("/plan.json"):
                continue
            plan = common.record_payload(object_json(package.objects[library_artifacts.object_path(row["hash"])]))
            if skipped_versions.intersection(plan["candidate_versions"].values()):
                conflicts.append(f"项目 {row['project_id']} 的冻结候选证据存在不同来源身份；请使用仅资料包。")
    old_claims = {row["claim_id"] for row in matching["atom_versions"]}
    incoming_claims = {row["claim_id"] for row in incoming["atom_versions"] if row["hash"] not in skipped_versions}
    for claim in incoming_claims & old_claims:
        if local["atoms"].get((claim,)) != incoming_index["atoms"].get((claim,)):
            conflict("atoms", claim)
    for row in incoming["atom_versions"]:
        if row["hash"] not in skipped_versions:
            if row["claim_id"] in old_claims and (row["hash"],) not in local["atom_versions"]:
                conflict("atom_versions", row["claim_id"])
            else:
                add("atom_versions", row)
    for row in incoming["atoms"]:
        if row["version_hash"] not in skipped_versions and row["claim_id"] not in old_claims:
            add("atoms", row)
    atom_rows = {row["hash"]: object_json(row["payload"]) for row in incoming["atom_versions"]}
    source_rows = {row["hash"]: row for row in incoming["source_versions"]}
    current_sources = {row["id"]: row["current_hash"] for row in incoming["sources"]}
    available = {row["hash"] for row in matching["atom_versions"] + additions["atom_versions"]}
    active = {}
    for row in additions["atoms"]:
        version = row["version_hash"]
        atom = atom_rows[version]
        if current_sources[atom["source_id"]] == atom["source_hash"]:
            active[version] = atom
    entries = {}
    for atom in active.values():
        versions = entries.setdefault(atom["source_id"], {"versions": {}})["versions"]
        digest = atom["source_hash"]
        if digest not in versions:
            versions[digest] = object_json(source_rows[digest]["metadata"])

    # Local increment judgments are not overwritten. Reassess only new active
    # evidence; historical assessments may be kept if every reference survives.
    for row in incoming["increments"]:
        version = row["target_hash"]
        if version in skipped_versions or version in active or (version,) in local["increments"]:
            continue
        if version not in available:
            continue
        delta = object_json(row["payload"])
        if any(ref["version_hash"] not in available for ref in delta["related_ids"]):
            skipped_dependencies += 1
            delta = dict(evidence_hash=information.evidence_version(atom_rows[version]), relation="pending",
                         related_ids=[], increment="", reason="导入去重后原增量引用不可用，待重新评估",
                         compared=0, eligible=0, method="transfer")
            row = dict(row, payload=storage.encode(delta))
        additions["increments"].append(row)

    # Event payload/identity is immutable; sequence belongs to the destination.
    by_evidence = {(atom["id"], information.evidence_version(atom)): version for version, atom in atom_rows.items()}
    event_ids = {row["id"] for row in matching["verification_events"]}
    incoming_targets = {}
    for row in incoming["verification_targets"]:
        incoming_targets.setdefault(row["event_id"], set()).add(row["version_hash"])
    local_targets = {}
    for row in matching["verification_targets"]:
        local_targets.setdefault(row["event_id"], set()).add(row["version_hash"])
    for row in sorted(incoming["verification_events"], key=lambda r: r["seq"]):
        event = object_json(row["payload"])
        old = local["verification_events"].get((row["id"],))
        if old:
            if old["payload"] != row["payload"] or local_targets.get(row["id"]) != incoming_targets.get(row["id"]):
                conflict("verification_events", row["id"])
            continue
        _, refs = event_references(event)
        if local_only_refs.intersection(refs.items()):
            conflicts.append(f"核验历史冲突：{row['id']} 涉及本地独有的核验判断，不会改变本地判断。")
            continue
        if (any(by_evidence[eid, version] not in available for eid, version in refs.items())
                or any(event.get(field) is not None and event[field] not in event_ids
                       for field in ("previous", "supersedes"))):
            skipped_dependencies += 1
            continue
        last_seq += 1
        additions["verification_events"].append(dict(row, seq=f"{last_seq:020d}"))
        event_ids.add(row["id"])
        for version in sorted(incoming_targets[row["id"]]):
            additions["verification_targets"].append(dict(event_id=row["id"], version_hash=version))
    for row in incoming["atom_revisions"]:
        if any(row[key] is not None and row[key] not in available for key in ("old_hash", "new_hash")):
            skipped_dependencies += 1
        else:
            add("atom_revisions", row)

    # An identical previously imported project is a no-op. Different project
    # histories are not merged or overwritten in this format.
    expected = {(row["project_id"], row["path"]) for row in incoming["project_files"]}
    existing_projects = {row["id"] for row in matching["projects"]}
    for table in PROJECT_TABLES:
        keys, _ = library_changes.TABLES[table]
        field = "id" if table == "projects" else "project_id"
        sent_by_project, here_by_project = defaultdict(list), defaultdict(list)
        for row in incoming[table]:
            sent_by_project[row[field]].append(row)
        for row in matching[table]:
            if table != "project_files" or (row[field], row["path"]) in expected:
                here_by_project[row[field]].append(row)
        for pid in existing_projects:
            sent, here = sent_by_project[pid], here_by_project[pid]
            if table != "selection_runs":
                sent = sorted(sent, key=lambda row: tuple(row[k] for k in keys))
                here = sorted(here, key=lambda row: tuple(row[k] for k in keys))
            if sent != here:
                conflict("研究项目", pid)
        additions[table] = [row for row in incoming[table] if row[field] not in existing_projects]

    objects = {}
    missing_objects = 0
    new_objects = {library_artifacts.object_path(row["hash"]) for row in additions["project_files"]}
    for name, raw in package.objects.items():
        path = common.safe_path(root / name)
        if path.exists():
            if common.file_digest(path)[0] != common.digest(raw):
                conflict("成果对象", name)
        elif name in new_objects:
            missing_objects += 1
        else:
            conflicts.append(f"本地已有项目缺少成果对象 {name}。")
        if name in new_objects:
            objects[name] = raw

    counts = dict(new_sources=len(additions["source_versions"]),
                  duplicate_sources=sum((row["hash"],) in local["source_versions"] for row in incoming["source_versions"]),
                  new_versions=len(additions["atom_versions"]), new_active=len(active),
                  duplicate_versions=sum((row["hash"],) in local["atom_versions"] or row["hash"] in skipped_versions
                                         for row in incoming["atom_versions"]),
                  new_projects=len(additions["projects"]), duplicate_projects=len(existing_projects),
                  new_objects=missing_objects, skipped_dependencies=skipped_dependencies)
    return ImportPlan(head, additions, active, entries, objects, counts, tuple(dict.fromkeys(conflicts)))


def assess_import(root, plan, generate=None):
    """Run the existing semantic increment engine only for newly active atoms."""
    require(not plan.conflicts, "存在导入冲突，不能评估或写入。")
    with closing(storage.open_library(Path(root) / "research.db")) as db:
        require(library_changes.head(db) == plan.head, "本地资料库已变化，请重新预检。")
        if not plan.active:
            return {}, {}
        def unavailable(*args):
            raise ValueError("需要可用的 AI 服务评估新增信息。")
        atoms = {atom["id"]: atom for atom in plan.active.values()}
        require(len(atoms) == len(plan.active), "待导入有效证据身份重复。")
        entries = {sid: {"versions": dict(record["versions"])} for sid, record in plan.entries.items()}
        with TemporaryDirectory(prefix="jinxuan-import-assess-") as tmp:
            decisions, metrics = library_increments.assess(db, atoms, entries, generate or unavailable, Path(tmp))
        require(library_changes.head(db) == plan.head, "本地资料库已变化，请重新预检。")
        require(decisions.keys() == plan.active.keys(), "增量评估未覆盖所有新信息。")
        return decisions, metrics


def import_package(root, plan, decisions):
    """One destination transaction; immutable files are written before their references."""
    require(not plan.conflicts, "存在导入冲突，未写入任何研究数据。")
    require(decisions.keys() == plan.active.keys(), "请完成新增信息的增量评估。")
    root = Path(root)
    with closing(storage.open_library(root / "research.db")) as db, library_artifacts.transaction(db, root) as touched:
        require(library_changes.head(db) == plan.head, "本地资料库已变化，请重新预检。")
        for name, raw in plan.objects.items():
            target = common.safe_path(root / name)
            if target.exists():
                require(common.file_digest(target)[0] == common.digest(raw), "本地成果对象已变化。")
            else:
                common.atomic(target, raw)
                touched.add("sha256:" + target.name)
        insert_rows(db, plan.rows)
        library_increments.save(db, decisions)
        require(db.execute("PRAGMA foreign_key_check").fetchone() is None, "导入后数据引用不完整。")
    return dict(plan.counts, relations=dict(Counter(row["relation"] for row in decisions.values())))
