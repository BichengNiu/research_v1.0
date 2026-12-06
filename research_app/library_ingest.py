"""Independent, temporary intake batches using the established Retrieve workflow.

The only published shared data are accepted SQLite records and immutable raw
files. A batch is not a research project. Historical projects are not imported.
"""
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from research_app import storage, workflow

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


def publish_batch(root, folder):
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
        by_source = defaultdict(list)
        for atom in atoms.values():
            if atom["source"] not in jobs:
                raise ValueError("evidence outside accepted intake")
            by_source[atom["source"]].append(atom)
        inserted = 0
        created = []
        try:
            with closing(storage.open_library(root / "research.db")) as db, storage.transaction(db):
                for source, job in jobs.items():
                    if not source.startswith(f"sources/{folder.name}/"):
                        raise ValueError("intake source identity is not globally scoped")
                    digest = job["source_hash"]
                    sid = information.source_id(source)
                    destination = common.safe_path(root / source)
                    existing = db.execute("SELECT source_id,path FROM source_versions WHERE hash=?", (digest,)).fetchone()
                    if existing:
                        # A retry may encounter a previously committed batch; never change its data.
                        if existing != (sid, source):
                            raise ValueError("source was accepted by another batch; refresh intake")
                        if common.file_digest(destination)[0] != digest:
                            raise ValueError("accepted library source changed")
                        continue
                    document = retrieve.read_parse(lib, job)
                    version = registry[sid]["versions"][digest]
                    raw = common.read_bytes(common.source_path(folder / "sources", source))
                    if common.digest(raw) != digest:
                        raise ValueError("accepted source file changed")
                    if destination.exists():
                        if common.file_digest(destination)[0] != digest:
                            raise ValueError("immutable library source path conflict")
                    else:
                        # Write immutable bytes first; a failed SQL transaction leaves no visible record.
                        common.atomic(destination, raw)
                        created.append(destination)
                    metadata = dict(version, document={k: v for k, v in document.items() if k != "chunks"},
                                    acceptance={"run": run, "audit_hash": audit_hash, "profile": profiles[source]})
                    storage.add_source(db, sid, digest, source, metadata, document["chunks"])
                    chunk_ids = {chunk["chunk_id"] for chunk in document["chunks"]}
                    for atom in by_source[source]:
                        if (atom["source_id"] != sid or atom["source_hash"] != digest
                                or atom["chunk_id"] not in chunk_ids):
                            raise ValueError("accepted evidence does not match original source")
                        storage.put_atom(db, digest, atom)
                    inserted += 1
        except BaseException:
            # Only files created by the rolled-back batch can be removed here.
            for destination in created:
                destination.unlink(missing_ok=True)
            raise
        if state["phase"] != "library_committed":
            state.update(phase="library_committed", revision=state["revision"] + 1)
            workflow.save(folder / "state.json", state)
        return inserted
