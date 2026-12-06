"""Independent, temporary intake batches using the established Retrieve workflow.

The only published shared data are accepted SQLite records and immutable raw
files. A batch is not a research project. Historical projects are not imported.
"""
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import json
import shutil

from research_app import library_artifacts, library_changes, library_increments, storage, workflow

common = workflow.common
retrieve = workflow.retrieve
information = workflow.information


def initialize_batch(root, uploads, *, provider, api_key, credential_secret, ai_settings=None):
    """Reject already accepted bytes before bibliography/AI work; one active batch."""
    root = Path(root).resolve()
    intake = root / ".intake"
    intake.mkdir(parents=True, exist_ok=True)
    with workflow.project_lock(intake, timeout=5):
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
            if workflow.UUID.fullmatch(state_path.parent.name) and workflow.read(state_path)["phase"] != "library_committed":
                raise ValueError("请先完成当前资料入库批次")
        folder = workflow.initialize_workspace(intake, "资料入库", accepted, provider=provider,
                    api_key=api_key, credential_secret=credential_secret, ai_settings=ai_settings,
                    scoped_sources=True)
        return folder, duplicates


def initialize_web_batch(root, url, *, provider, api_key, credential_secret, ai_settings=None):
    """Capture a confirmed public page through the existing verified importer."""
    root = Path(root).resolve()
    intake = root / ".intake"
    intake.mkdir(parents=True, exist_ok=True)
    with workflow.project_lock(intake, timeout=5):
        for state_path in intake.glob("*/state.json"):
            if workflow.UUID.fullmatch(state_path.parent.name) and workflow.read(state_path)["phase"] != "library_committed":
                raise ValueError("请先完成当前资料入库批次")
        if provider == "deepseek" and not api_key:
            raise ValueError("请填写 DeepSeek API Key")
        destination = intake / uuid4().hex
        with TemporaryDirectory(prefix=".initializing-", dir=intake) as temporary:
            folder = Path(temporary) / intake.name / destination.name
            state = workflow.stage_project(folder, "网页资料入库", [], True, provider=provider,
                                           api_key=api_key, credential_secret=credential_secret,
                                           ai_settings=ai_settings)
            state["analysis_web_url"] = url
            workflow.analysis_web_job(folder, state, None, path_prefix=destination.name + "/web")
            source = state["sources"][0]
            with closing(storage.open_library(root / "research.db")) as db:
                if db.execute("SELECT 1 FROM source_versions WHERE hash=?", (source["hash"],)).fetchone():
                    return None, [source["label"]]
            state["revision"] += 1
            workflow.save(folder / "state.json", state)
            folder.rename(destination)
        return destination, []


def capture_object(root, store, receipt, created=None):
    """Preserve raw HTML independently of its normalized web snapshot."""
    digest = (receipt or {}).get("raw_hash")
    if not digest:
        return
    destination = common.safe_path(root / library_artifacts.object_path(digest))
    if destination.exists():
        if common.file_digest(destination)[0] != digest:
            raise ValueError("raw capture object corruption")
        return
    if created is None:
        raise ValueError("accepted raw capture missing")
    raw = common.read_bytes(common.safe_path(store / "raw" / (digest[7:] + ".html")))
    if common.digest(raw) != digest:
        raise ValueError("raw capture changed")
    common.atomic(destination, raw)
    created.append(destination)


def publish_batch(root, folder, generate):
    """Import a fully accepted batch once. Never scan the existing corpus."""
    root, folder = Path(root).resolve(), Path(folder).resolve()
    intake = root / ".intake"
    if folder.parent != intake or not workflow.UUID.fullmatch(folder.name):
        raise ValueError("not a shared-library intake batch")
    with workflow.project_lock(intake, timeout=5), workflow.project_lock(folder, timeout=5):
        state = workflow.read_project(folder)
        if state is None or state["phase"] not in {"evidence_review", "library_committed"}:
            raise ValueError("intake extraction has not been accepted")
        run = state["catalog_run"]
        plan, audit, atoms, audit_hash = retrieve.read_publication(folder, run, allow_selection=False)
        if audit["status"] not in {"passed", "provisional"}:
            raise ValueError("intake extraction was blocked")
        lib = folder / "library"
        registry = common.load_record(lib / "sources.json")["sources"]
        jobs = {job["source"]: job for job in plan["jobs"]}
        profiles = {row["source"]: row for row in audit["profiles"]}
        captures = {row["source"]: row for row in plan["web_captures"]}
        by_source = defaultdict(list)
        for atom in atoms.values():
            if atom["source"] not in jobs:
                raise ValueError("evidence outside accepted intake")
            by_source[atom["source"]].append(atom)
        created = []
        prepared = []
        entries = {}
        new_atoms = {}
        with closing(storage.open_library(root / "research.db")) as db:
            head = library_changes.head(db)
            for source, job in jobs.items():
                if not source.startswith(f"sources/{folder.name}/"):
                    raise ValueError("intake source identity is not globally scoped")
                digest = job["source_hash"]
                sid = information.source_id(source)
                destination = common.safe_path(root / source)
                existing = db.execute("SELECT source_id,path FROM source_versions WHERE hash=?", (digest,)).fetchone()
                if existing:
                    if existing != (sid, source):
                        raise ValueError("source was accepted by another batch; refresh intake")
                    if common.file_digest(destination)[0] != digest:
                        raise ValueError("accepted library source changed")
                    capture_object(root, lib / "web", captures.get(source))
                    continue
                document = retrieve.read_parse(lib, job)
                version = registry[sid]["versions"][digest]
                raw = common.read_bytes(common.source_path(folder / "sources", source))
                if common.digest(raw) != digest:
                    raise ValueError("accepted source file changed")
                metadata = dict(version, label=next(row["label"] for row in state["sources"] if row["source"] == source),
                                document={k: v for k, v in document.items() if k != "chunks"},
                                acceptance={"run": run, "audit_hash": audit_hash, "profile": profiles[source],
                                            "parse_checksum": job["parse_checksum"], "capture": captures.get(source)})
                chunk_ids = {chunk["chunk_id"] for chunk in document["chunks"]}
                for atom in by_source[source]:
                    if (atom["source_id"] != sid or atom["source_hash"] != digest
                            or atom["chunk_id"] not in chunk_ids):
                        raise ValueError("accepted evidence does not match original source")
                    new_atoms[atom["id"]] = atom
                entries.setdefault(sid, {"versions": {}})["versions"][digest] = metadata
                prepared.append((sid, digest, source, destination, raw, metadata, document["chunks"]))
            if prepared:
                identity = common.key([head, audit_hash, library_increments.increments.RULE,
                                       library_increments.increments.PROMPT, getattr(generate, "execution_identity", None)])
                assessments, _ = library_increments.assess(db, new_atoms, entries, generate,
                                     folder / "checkpoints" / run / "shared-increments" / identity)
                try:
                    with storage.transaction(db):
                        if library_changes.head(db) != head:
                            raise ValueError("library changed during assessment; retry intake")
                        for sid, digest, source, destination, raw, metadata, chunks in prepared:
                            if destination.exists():
                                if common.file_digest(destination)[0] != digest:
                                    raise ValueError("immutable library source path conflict")
                            else:
                                common.atomic(destination, raw)
                                created.append(destination)
                            capture_object(root, lib / "web", metadata["acceptance"]["capture"], created)
                            storage.add_source(db, sid, digest, source, metadata, chunks)
                            for atom in by_source[source]:
                                storage.put_atom(db, digest, atom)
                        library_increments.save(db, assessments)
                except BaseException:
                    for destination in created:
                        destination.unlink(missing_ok=True)
                    raise
        inserted = len(prepared)
        if state["phase"] != "library_committed":
            state.update(phase="library_committed", revision=state["revision"] + 1)
            workflow.save(folder / "state.json", state)
        return inserted


def finish_batch(root, folder):
    """Discard only committed staging after the caller has confirmed durability."""
    root, folder = Path(root).resolve(), Path(folder).resolve()
    intake = root / ".intake"
    if folder.parent != intake or not workflow.UUID.fullmatch(folder.name):
        raise ValueError("invalid intake batch")
    with workflow.project_lock(intake, timeout=5), workflow.project_lock(folder, timeout=5), \
            workflow.project_lock(folder, "credential", timeout=5):
        state = workflow.read_project(folder)
        if not state or state["phase"] != "library_committed":
            raise ValueError("only committed intake can be cleaned")
        with closing(storage.open_library(root / "research.db")) as db:
            for source in state["sources"]:
                row = db.execute("SELECT path,metadata FROM source_versions WHERE hash=?", (source["hash"],)).fetchone()
                if not row or row[0] != source["source"] or common.file_digest(
                        common.safe_path(root / row[0]))[0] != source["hash"]:
                    raise ValueError("accepted source missing or changed; preserve intake")
                capture_object(root, folder / "library/web", json.loads(row[1])["acceptance"].get("capture"))
        shutil.rmtree(folder)
