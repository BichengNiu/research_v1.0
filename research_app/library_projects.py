"""Research projects refer to the shared library, never own source material."""
from contextlib import closing
import json
from pathlib import Path
import shutil
from uuid import uuid4

from research_app import library_admin, library_changes, search, storage, workflow

common = workflow.common
selection = workflow.selection


def create(root, name, objective):
    if not common.nonempty(name) or not common.nonempty(objective):
        raise ValueError("请填写项目名称和研究问题")
    project_id = uuid4().hex
    with closing(storage.open_library(Path(root) / "research.db")) as db, storage.transaction(db):
        db.execute("INSERT INTO projects VALUES (?,?,?)", (project_id, name.strip(), objective.strip()))
    return project_id


def list_projects(db):
    return [dict(id=pid, name=name, objective=objective) for pid,name,objective in
            db.execute("SELECT id,name,objective FROM projects ORDER BY name,id")]


def project(db, project_id):
    if not isinstance(project_id,str) or not workflow.UUID.fullmatch(project_id):
        raise ValueError("invalid project ID")
    row = db.execute("SELECT name,objective FROM projects WHERE id=?", (project_id,)).fetchone()
    if row is None:
        raise ValueError("project does not exist")
    return dict(id=project_id,name=row[0],objective=row[1])


def folder_for(root, project_id):
    if not isinstance(project_id,str) or not workflow.UUID.fullmatch(project_id):
        raise ValueError("invalid project ID")
    return common.safe_path(Path(root).resolve() / "projects" / project_id)


def select(root, project_id, scope, confirmation, generate):
    """Review every atom in the explicitly confirmed query scope and freeze versions.

    An empty filter means the complete active corpus, not an automatic lexical
    cutoff. No model is used for extraction, and no source is copied.
    """
    if (not isinstance(scope,dict) or not common.nonempty(confirmation)
            or not set(scope) <= {"query","source","category","period","subject","subtype",
                                  "event_time","published","institution","tag"}):
        raise ValueError("explicit research scope confirmation required")
    root = Path(root).resolve()
    folder = folder_for(root,project_id)
    folder.mkdir(parents=True,exist_ok=True)
    with workflow.project_lock(folder,timeout=5), closing(storage.open_library(root/"research.db")) as db:
        db.execute("BEGIN")
        head = library_changes.head(db)
        info = project(db,project_id)
        candidates = search.query_library(db,**scope)
        db.commit()
        if not candidates:
            raise ValueError("no accepted evidence in the confirmed scope")
        atoms = {atom["id"]:atom for _,atom in candidates}
        versions = {atom["id"]:version for version,atom in candidates}
        if len(atoms) != len(candidates):
            raise ValueError("duplicate active evidence ID")
        policy = workflow.selection_policy(getattr(generate,"execution_identity",None))
        review_key = common.key([info["objective"], scope, confirmation, policy, versions])
        request = dict(run=common.key([project_id, head, review_key])[:32], objective=info["objective"],
                       scope=scope, scope_confirmation=confirmation, candidate_hash=common.key(versions))
        previous = db.execute("SELECT run_id,audit_hash FROM selection_runs WHERE project_id=? AND review_key=? "
                              "ORDER BY rowid DESC LIMIT 1", (project_id,review_key)).fetchone()
        # The existing review engine keeps bounded model concurrency, receipts,
        # output-truncation splitting and explicit exclusion reasons.
        if previous:
            old_plan, _, _, old_hash = workflow.retrieve.read_publication(folder,previous[0])
            if old_hash != previous[1] or old_plan["candidate_versions"] != versions:
                raise ValueError("previous selection does not match database")
            decisions, receipts = old_plan["decisions"],old_plan["review_receipts"]
        else:
            decisions, receipts = workflow.review_selection(folder,request,generate,atoms,{},policy)
        chosen = selection.selected_atoms(atoms,decisions)
        if not chosen:
            raise ValueError("no evidence matched the research question")
        run = request["run"]
        final,_ = common.run_paths(folder,run,"retrieve")
        published = False
        try:
            with storage.transaction(db):
                if library_changes.head(db) != head:
                    raise ValueError("library changed during selection; retry with current data")
                inventory, profiles, books, jobs, captures = [], [], {}, [], []
                for atom in chosen.values():
                    source = atom["source"]
                    if source in books:
                        continue
                    sid,path,meta = library_admin.source_version(db,atom["source_hash"])
                    if path != source or sid != atom["source_id"]:
                        raise ValueError("selected source identity mismatch")
                    inventory.append(dict(source=source,source_hash=atom["source_hash"],size=meta["size"]))
                    profiles.append(meta["acceptance"]["profile"])
                    jobs.append(dict(source=source,parse_checksum=meta["acceptance"]["parse_checksum"]))
                    fields = dict(meta.get("bibliography",{}))
                    for k,v in meta.get("web",{}).items():
                        field = "date" if k == "publication_date" else k
                        if field in {"title","publisher","date","url","language"} and common.nonempty(v):
                            fields.setdefault(field,dict(value=v,source="网页原件"))
                    books[source] = dict(fields=fields,source_type=meta.get("source_type"))
                    if meta["acceptance"].get("capture"):
                        captures.append(meta["acceptance"]["capture"])
                used = [versions[eid] for eid in chosen]
                verification = library_admin.verification_context(db,used)
                delta = {}
                for eid in chosen:
                    row = db.execute("SELECT payload FROM increments WHERE target_hash=?",(versions[eid],)).fetchone()
                    if row:
                        delta[eid] = json.loads(row[0])
                plan = dict(selection_version=selection.SHARED_SELECTION,atom_version=workflow.validate.ATOM_VERSION,
                            objective=info["objective"],method="shared_scope",scope=scope,
                            scope_confirmation=confirmation,candidate_versions=versions,decisions=decisions,
                            review_receipts=receipts,policy=policy,inventory=inventory,jobs=jobs,
                            profiles=profiles,web_captures=captures,books=books,verification=verification,
                            increments={"decisions":delta} if delta else {})
                verified = selection.publish_shared(folder,run,plan,chosen)
                published = True
                storage.freeze_selection(db,project_id,run,used)
                db.execute("INSERT INTO selection_runs VALUES (?,?,?,?)",(project_id,run,verified[3],review_key))
        except BaseException:
            if published:
                shutil.rmtree(final)
            raise
        workflow.clear_run_checkpoints(folder,run)
        return run,verified


def runs(db,project_id):
    project(db,project_id)
    return [run for (run,) in db.execute("SELECT run_id FROM selection_runs WHERE project_id=? ORDER BY rowid",
                                        (project_id,))]


def read_selection(root,project_id,run):
    with closing(storage.open_library(Path(root)/"research.db")) as db:
        project(db,project_id)
        row = db.execute("SELECT audit_hash FROM selection_runs WHERE project_id=? AND run_id=?",
                         (project_id,run)).fetchone()
        if row is None:
            raise ValueError("unknown project selection")
        verified = workflow.retrieve.read_publication(folder_for(root,project_id),run)
        if verified[3] != row[0]:
            raise ValueError("selection publication does not match database")
        actual = {v for (v,) in db.execute("SELECT version_hash FROM selections WHERE project_id=? AND run_id=?",
                                          (project_id,run))}
        if actual != {verified[0]["candidate_versions"][eid] for eid in verified[2]}:
            raise ValueError("selection references do not match database")
        return verified
