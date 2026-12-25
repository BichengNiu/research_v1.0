"""Independent, temporary intake batches using the established Retrieve workflow.

Only accepted atomic evidence and provenance enter the shared library.
Original files and full parsed text exist only in intake staging.
"""
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from uuid import uuid4
import shutil
import sqlite3

from research_app import library_changes, library_increments, storage
from research_app import projects as projects_mod
from research_core import common
from research_app import jobs as jobs_mod

from research_core import retrieve
from research_core import information


def initialize_batch(root, uploads, *, provider, api_key, credential_secret, ai_settings=None, progress=None):
    """Reject already accepted bytes before bibliography/AI work; one active batch."""
    root = Path(root).resolve()
    intake = root / ".intake"
    intake.mkdir(parents=True, exist_ok=True)
    with projects_mod.project_lock(intake, timeout=5):
        with closing(storage.open_library(root / "research.db")) as db:
            accepted = []
            duplicates = []
            seen = set()
            for name, raw in uploads:
                digest = common.digest(raw)
                if digest in seen or db.execute("SELECT 1 FROM source_versions WHERE hash=?", (digest,)).fetchone():
                    duplicates.append(name)
                    continue
                seen.add(digest)
                accepted.append((name, raw))
        if not accepted:
            if not duplicates:
                raise ValueError("请选择资料")
            return None, duplicates
        for state_path in intake.glob("*/state.json"):
            if projects_mod.UUID.fullmatch(state_path.parent.name) and projects_mod.read(state_path)["phase"] != "library_committed":
                raise ValueError("请先完成当前资料入库批次")
        folder = jobs_mod.initialize_workspace(intake, "资料入库", accepted, provider=provider,
                    api_key=api_key, credential_secret=credential_secret, ai_settings=ai_settings,
                    scoped_sources=True, **({"progress": progress} if progress else {}))
        return folder, duplicates


def initialize_web_batch(root, url, *, provider, api_key, credential_secret, ai_settings=None, progress=None):
    """Capture a confirmed public page through the existing verified importer."""
    root = Path(root).resolve()
    intake = root / ".intake"
    intake.mkdir(parents=True, exist_ok=True)
    with projects_mod.project_lock(intake, timeout=5):
        for state_path in intake.glob("*/state.json"):
            if projects_mod.UUID.fullmatch(state_path.parent.name) and projects_mod.read(state_path)["phase"] != "library_committed":
                raise ValueError("请先完成当前资料入库批次")
        if provider == "deepseek" and not api_key:
            raise ValueError("请填写 DeepSeek API Key")
        destination = intake / uuid4().hex
        with common.temporary_directory(prefix=".initializing-", dir=intake) as temporary:
            folder = Path(temporary) / intake.name / destination.name
            state = projects_mod.stage_project(folder, "网页资料入库", [], True, provider=provider,
                                           api_key=api_key, credential_secret=credential_secret,
                                           ai_settings=ai_settings)
            state["analysis_web_url"] = url
            jobs_mod.JOBS["analysis_web_queued"](folder, state, None, path_prefix=destination.name + "/web")
            source = state["sources"][0]
            if progress:
                progress(1, 1, 0, 0)
            with closing(storage.open_library(root / "research.db")) as db:
                if db.execute("SELECT 1 FROM source_versions WHERE hash=?", (source["hash"],)).fetchone():
                    return None, [source["label"]]
            state["revision"] += 1
            projects_mod.save(folder / "state.json", state)
            common.shared(folder.rename, destination)
        return destination, []


def has_pending_review(state):
    return state["phase"] == "blocked" and state.get("retry") == "retrieve_queued" and bool(
        state.get("error_type") == "BatchReviewError" or state.get("extraction_issues"))


def pending_publication(folder, state):
    """Expose only completed document receipts while a validation failure is pending."""
    if not has_pending_review(state):
        raise ValueError("intake has no pending extraction review")
    run = state["retrieve_run"]
    _, lib, _, work = retrieve.roots(folder, run)
    plan = retrieve.load_plan(work)
    profiles, atoms, documents = {}, {}, {}
    for job in plan["jobs"]:
        if job["action"] != "reuse" and (job["action"] != "scan" or not (
                work / (job["key"] + ".json")).is_file()):
            continue
        source = job["source"]
        bundle, coverage, checksum = retrieve.accepted_document(work, lib, job, run, plan["required_review"])
        profiles[source] = dict(source=source, action=job["action"], status=coverage["status"],
                                coverage=coverage, record_checksum=checksum)
        documents[source] = retrieve.read_parse(lib, job)
        for atom in bundle["evidence"]:
            if atom["source"] != source or atom["id"] in atoms or not information.IDENTITY_FIELDS <= atom.keys():
                raise ValueError("invalid evidence in accepted intake")
            atoms[atom["id"]] = atom
    return plan, profiles, atoms, documents


def committed_sources(root, state):
    with closing(storage.open_library(root / "research.db")) as db:
        return {row["source"] for row in state["sources"] if db.execute(
            "SELECT 1 FROM source_versions WHERE hash=? AND path=?", (row["hash"], row["source"])).fetchone()}


def publish_batch(root, folder, generate, *, sources=None, progress=None):
    """Import accepted sources once, including a selected subset of a paused intake.

    progress(stage, done, total, requests) reports "assess" then "commit"."""
    note = progress or (lambda *_: None)
    root, folder = Path(root).resolve(), Path(folder).resolve()
    intake = root / ".intake"
    if folder.parent != intake or not projects_mod.UUID.fullmatch(folder.name):
        raise ValueError("not a shared-library intake batch")
    with projects_mod.project_lock(intake, timeout=5), projects_mod.project_lock(folder, timeout=5):
        state = projects_mod.read_project(folder)
        if state is None or (sources is None and state["phase"] not in {"evidence_review", "library_committed"}):
            raise ValueError("intake extraction has not been accepted")
        lib = folder / "library"
        if sources is None:
            run = state["catalog_run"]
            plan, audit, atoms, audit_hash = retrieve.read_publication(folder, run, allow_selection=False)
            if audit["status"] not in {"passed", "provisional"}:
                raise ValueError("intake extraction was blocked")
            profiles = {row["source"]: row for row in audit["profiles"]}
            registry = common.load_record(lib / "sources.json")["sources"]
        else:
            run = state["retrieve_run"]
            plan, profiles, atoms, documents = pending_publication(folder, state)
            if not sources or not set(sources) <= profiles.keys():
                raise ValueError("只能确认已验收的资料。")
            registry = information.register_sources(lib, plan["inventory"], documents,
                books=state.get("frozen_books", state["books"]), captures=plan["web_captures"])["sources"]
            audit_hash = common.digest(common.canonical([run, *[profiles[source] for source in sorted(sources)]]))
        jobs = {job["source"]: job for job in plan["jobs"]}
        captures = {row["source"]: row for row in plan["web_captures"]}
        by_source = defaultdict(list)
        for atom in atoms.values():
            if atom["source"] not in jobs:
                raise ValueError("evidence outside accepted intake")
            by_source[atom["source"]].append(atom)
        prepared = []
        entries = {}
        new_atoms = {}
        with closing(storage.open_library(root / "research.db")) as db:
            head = library_changes.head(db)
            for source, job in jobs.items():
                if sources is not None and source not in sources:
                    continue
                if not source.startswith(f"sources/{folder.name}/"):
                    raise ValueError("intake source identity is not globally scoped")
                digest = job["source_hash"]
                sid = information.source_id(source)
                existing = db.execute("SELECT source_id,path FROM source_versions WHERE hash=?", (digest,)).fetchone()
                if existing:
                    if existing != (sid, source):
                        raise ValueError("source was accepted by another batch; refresh intake")
                    continue
                document = retrieve.read_parse(lib, job)
                version = registry[sid]["versions"][digest]
                raw = common.read_bytes(common.source_path(folder / "sources", source))
                if common.digest(raw) != digest:
                    raise ValueError("accepted source file changed")
                metadata = dict(version, label=next(row["label"] for row in state["sources"] if row["source"] == source),
                                acceptance={"run": run, "audit_hash": audit_hash, "profile": profiles[source],
                                            "parse_checksum": job["parse_checksum"], "capture": captures.get(source)})
                if "confirmation" in job:
                    metadata["acceptance"]["confirmation"] = job["confirmation"]
                chunk_ids = {chunk["chunk_id"] for chunk in document["chunks"]}
                for atom in by_source[source]:
                    if (atom["source_id"] != sid or atom["source_hash"] != digest
                            or atom["chunk_id"] not in chunk_ids):
                        raise ValueError("accepted evidence does not match original source")
                    new_atoms[atom["id"]] = atom
                entries.setdefault(sid, {"versions": {}})["versions"][digest] = metadata
                prepared.append((sid, digest, source, metadata))
            if prepared:
                identity = common.key([head, audit_hash, library_increments.increments.RULE,
                                       library_increments.increments.PROMPT, getattr(generate, "execution_identity", None)])
                total = len(new_atoms)
                note("assess", 0, total, 0)
                assessments, metrics = library_increments.assess(
                    db, new_atoms, entries, generate, folder / "checkpoints" / run / "shared-increments" / identity,
                    progress=lambda done, requests: note("assess", done, total, requests))
                note("commit", total, total, metrics["model_calls"])
                with storage.transaction(db):
                    if library_changes.head(db) != head:
                        raise ValueError("library changed during assessment; retry intake")
                    for sid, digest, source, metadata in prepared:
                        storage.add_source(db, sid, digest, source, metadata)
                        for atom in by_source[source]:
                            storage.put_atom(db, digest, atom)
                    library_increments.save(db, assessments)
        inserted = len(prepared)
        if sources is None and state["phase"] != "library_committed":
            state.update(phase="library_committed", revision=state["revision"] + 1)
            projects_mod.save(folder / "state.json", state)
        return inserted


def discard_batch(root, folder, *, failed_only=False):
    """Remove an unpublished, idle intake without writing to the shared library."""
    intake = Path(root).resolve() / ".intake"
    folder = Path(folder).absolute()
    if folder.parent != intake or not projects_mod.UUID.fullmatch(folder.name) or folder.resolve() != folder:
        raise ValueError("无效的入库批次。")
    with projects_mod.project_lock(intake, timeout=5), projects_mod.project_lock(folder), \
            projects_mod.project_lock(folder, "credential", timeout=5):
        if folder.resolve() != folder:
            raise ValueError("无效的入库批次。")
        state = projects_mod.read_project(folder)
        if not state or state["phase"] not in {"bibliography_review", "blocked", "evidence_review"}:
            raise ValueError("只可放弃未入库且未运行的批次。")
        # Publication commits SQLite before saving the batch phase.
        database = (intake.parent / "research.db").as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(database, uri=True)) as db:
                committed = {row["source"] for row in state["sources"]
                             if db.execute("SELECT 1 FROM source_versions WHERE hash=? AND path=?",
                                           (row["hash"], row["source"])).fetchone()}
        except sqlite3.Error as exc:
            raise ValueError("无法核实本批是否已经入库，请稍后重试。") from exc
        # Subsets already confirmed are durable in research.db; only the pending files are dropped.
        if committed and not has_pending_review(state):
            raise ValueError("只可放弃未入库且未运行的批次。")
        if failed_only:
            _, profiles, _, _ = pending_publication(folder, state)
            if profiles.keys() - committed:
                raise ValueError("请先确认所有已验收的资料入库。")
        shutil.rmtree(folder)


def finish_batch(root, folder):
    """Discard only committed staging after the caller has confirmed durability."""
    root, folder = Path(root).resolve(), Path(folder).resolve()
    intake = root / ".intake"
    if folder.parent != intake or not projects_mod.UUID.fullmatch(folder.name):
        raise ValueError("invalid intake batch")
    with projects_mod.project_lock(intake, timeout=5), projects_mod.project_lock(folder, timeout=5), \
            projects_mod.project_lock(folder, "credential", timeout=5):
        state = projects_mod.read_project(folder)
        if not state or state["phase"] != "library_committed":
            raise ValueError("only committed intake can be cleaned")
        with closing(storage.open_library(root / "research.db")) as db:
            for source in state["sources"]:
                row = db.execute("SELECT path FROM source_versions WHERE hash=?", (source["hash"],)).fetchone()
                if not row or row[0] != source["source"]:
                    raise ValueError("accepted source metadata missing; preserve intake")
            _, _, atoms, _ = retrieve.read_publication(folder, state["catalog_run"], allow_selection=False)
            for atom in atoms.values():
                version = storage.atom_version(atom["source_hash"], atom)
                if db.execute("SELECT 1 FROM atom_versions WHERE hash=? AND payload=?",
                              (version, storage.encode(atom))).fetchone() is None:
                    raise ValueError("accepted atom missing or changed; preserve intake")
        shutil.rmtree(folder)


def finish_committed_batches(root):
    """The caller has established durability; dispose of accepted staging."""
    cleaned = []
    for path in sorted((Path(root) / ".intake").glob("*/state.json")):
        folder = path.parent
        if projects_mod.UUID.fullmatch(folder.name) and projects_mod.read(path)["phase"] == "library_committed":
            finish_batch(root, folder)
            cleaned.append(folder.name)
    return cleaned
