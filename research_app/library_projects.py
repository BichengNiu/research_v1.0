"""Research projects refer to the shared library, never own source material."""
from contextlib import closing
import json
from pathlib import Path
import shutil
from uuid import uuid4

from research_app import library_admin, library_artifacts, library_changes, search, storage
from research_app import jobs as jobs_mod
from research_app import projects as projects_mod
from research_core import common
from research_app.stages import selection as selection_mod
from research_core import retrieve
from research_core import validate

from research_core import selection


def create(root, name, objective, *, provider="deepseek", ai_settings=None):
    if not common.nonempty(name) or not common.nonempty(objective):
        raise ValueError("请填写项目名称和研究问题")
    project_id = uuid4().hex
    with closing(storage.open_library(Path(root) / "research.db")) as db, storage.transaction(db):
        db.execute("INSERT INTO projects VALUES (?,?,?)", (project_id, name.strip(), objective.strip()))
        save_state(db,project_id,dict(name=name.strip(),objective=objective.strip(),phase="new",revision=0,calls_total=0,
            provider=provider,ai_settings=projects_mod.resolve_ai_settings(provider,ai_settings),online=False,
            sources=[],books={},frozen_books={},history=[],analysis_history=[],feedback=[],shared_library=True))
    return project_id


def list_projects(db):
    return [dict(id=pid, name=name, objective=objective) for pid,name,objective in
            db.execute("SELECT id,name,objective FROM projects ORDER BY name,id")]


def project(db, project_id):
    if not isinstance(project_id,str) or not projects_mod.UUID.fullmatch(project_id):
        raise ValueError("invalid project ID")
    row = db.execute("SELECT name,objective FROM projects WHERE id=?", (project_id,)).fetchone()
    if row is None:
        raise ValueError("project does not exist")
    return dict(id=project_id,name=row[0],objective=row[1])


def folder_for(root, project_id):
    if not isinstance(project_id,str) or not projects_mod.UUID.fullmatch(project_id):
        raise ValueError("invalid project ID")
    return common.safe_path(Path(root).resolve() / "projects" / project_id)


SELECTION_JOB = "selection_queued"


def _check_scope(scope, confirmation):
    if (not isinstance(scope,dict) or not common.nonempty(confirmation)
            or not set(scope) <= {"query","source","category","period","subject","subtype",
                                  "event_time","published","institution","tag"}):
        raise ValueError("explicit research scope confirmation required")


def select(root, project_id, scope, confirmation, generate):
    """Review every atom in the explicitly confirmed query scope and freeze versions.

    An empty filter means the complete active corpus, not an automatic lexical
    cutoff. No model is used for extraction, and no source is copied.
    """
    _check_scope(scope, confirmation)
    root = Path(root).resolve()
    folder = folder_for(root,project_id)
    folder.mkdir(parents=True,exist_ok=True)
    with projects_mod.project_lock(folder,timeout=5), closing(storage.open_library(root/"research.db")) as db:
        return _select(db,root,folder,project_id,scope,confirmation,generate)


def _select(db, root, folder, project_id, scope, confirmation, generate, run_head=None,
            frozen_versions=None, progress=None):
    """Run one selection while the caller holds the project lock.

    A queued selection passes the head recorded when it was queued, so a retry after its own
    blocked-state writes keeps the same run and resumes from its checkpoints.
    """
    db.execute("BEGIN")
    head = library_changes.head(db)
    info = project(db,project_id)
    if frozen_versions is None:
        candidates = search.query_library(db,**scope)
    else:
        rows = db.execute(
            "SELECT j.value,v.payload FROM json_each(?) j LEFT JOIN atom_versions v ON v.hash=j.value "
            "ORDER BY j.key", (json.dumps(frozen_versions),))
        candidates = [(version, json.loads(payload)) for version, payload in rows]
    db.commit()
    if not candidates:
        raise ValueError("no accepted evidence in the confirmed scope")
    atoms = {atom["id"]:atom for _,atom in candidates}
    versions = {atom["id"]:version for version,atom in candidates}
    if len(atoms) != len(candidates):
        raise ValueError("duplicate active evidence ID")
    policy = selection_mod.selection_policy(getattr(generate,"execution_identity",None))
    review_key = common.key([info["objective"], scope, confirmation, policy, versions])
    run_head = head if run_head is None else run_head
    request = dict(run=common.key([project_id, run_head, review_key])[:32], objective=info["objective"],
                   scope=scope, scope_confirmation=confirmation, candidate_hash=common.key(versions))
    previous = db.execute("SELECT run_id,audit_hash FROM selection_runs WHERE project_id=? AND review_key=? "
                          "ORDER BY rowid DESC", (project_id,review_key)).fetchall()
    # The existing review engine keeps bounded model concurrency, receipts,
    # output-truncation splitting and explicit exclusion reasons.
    if previous:
        old_verified = _read_selection(db,root,project_id,folder,*previous[0])
        old_plan = old_verified[0]
        if old_plan["candidate_versions"] != versions:
            raise ValueError("previous selection does not match database")
        decisions, receipts = old_plan["decisions"],old_plan["review_receipts"]
    else:
        prior = {}
        for row in db.execute("SELECT run_id,audit_hash FROM selection_runs WHERE project_id=? "
                              "ORDER BY rowid DESC", (project_id,)):
            frozen = _read_selection(db,root,project_id,folder,*row)[0]
            if (frozen["objective"],frozen["scope"],frozen["scope_confirmation"],frozen["policy"]) != (
                    info["objective"],scope,confirmation,policy):
                continue
            prior = {eid:frozen["decisions"][eid] for eid,version in versions.items()
                     if frozen["candidate_versions"].get(eid) == version}
            if prior:
                break
        decisions, receipts = selection_mod.review_selection(folder,request,generate,atoms,prior,policy)
    chosen = selection.selected_atoms(atoms,decisions)
    if not chosen:
        raise ValueError("no evidence matched the research question")
    run = request["run"]
    final,_ = common.run_paths(folder,run,"retrieve")
    published = False
    try:
        with library_artifacts.transaction(db, root) as touched:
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
                jobs.append(dict(source=source,**{key: meta["acceptance"][key] for key in ("parse_checksum","confirmation")
                                                  if key in meta["acceptance"]}))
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
            increment_rows = dict(db.execute(
                "SELECT target_hash,payload FROM increments WHERE target_hash IN (SELECT value FROM json_each(?))",
                (storage.encode(used),)))
            delta = {eid: json.loads(increment_rows[versions[eid]]) for eid in chosen
                     if versions[eid] in increment_rows}
            plan = dict(selection_version=selection.SHARED_SELECTION,atom_version=validate.ATOM_VERSION,
                        objective=info["objective"],method="shared_scope",scope=scope,
                        scope_confirmation=confirmation,candidate_versions=versions,decisions=decisions,
                        review_receipts=receipts,policy=policy,inventory=inventory,jobs=jobs,
                        profiles=profiles,web_captures=captures,books=books,verification=verification,
                        increments={"decisions":delta} if delta else {})
            for index, row in enumerate(previous):
                existing = old_verified if index == 0 else _read_selection(db,root,project_id,folder,*row)
                if existing[0]["selection"] == plan and existing[2] == chosen:
                    run, verified = row[0], existing
                    break
            else:
                verified = selection.publish_shared(folder,run,plan,chosen,atoms)
                published = True
                storage.freeze_selection(db,project_id,run,used)
                db.execute("INSERT INTO selection_runs VALUES (?,?,?,?)",(project_id,run,verified[3],review_key))
                projects_mod.clear_run_checkpoints(folder,run)
                library_artifacts.capture_run(db,root,project_id,folder,run,touched)
            state = read_state(db,project_id)
            unchanged = state.get("catalog_run") == run and state.get("retrieve_run") == run
            if unchanged and state["phase"] != SELECTION_JOB:
                return run,verified
            if unchanged:
                state["phase"] = state["selection_request"]["return_phase"]
            else:
                state.update(phase="evidence_review",catalog_run=run,retrieve_run=run,
                             frozen_books=books,feedback=[],
                             sources=[dict(source=source,label=book["fields"].get("title",{}).get("value",source))
                                      for source,book in books.items()])
            state.pop("selection_request",None)
            if progress:
                jobs_mod.add_calls(state, progress.calls)
                state["reused_steps"] = progress.reused
            state["selection_execution"] = dict(run=run, service_changes=state.get("service_changes", []),
                                                model_calls=state.get("model_calls", 0))
            # The service that reviewed each run, so a later comparison can name what changed.
            state.setdefault("selection_services", {}).setdefault(
                run, dict(provider=state["provider"], ai_settings=state["ai_settings"]))
            state["revision"] += 1
            save_state(db,project_id,state)
    except BaseException:
        if published:
            shutil.rmtree(final)
        raise
    return run,verified


def candidate_atoms(db, versions):
    """Frozen atom payloads by evidence ID, in ID order."""
    rows = db.execute("SELECT j.key,v.payload FROM json_each(?) j LEFT JOIN atom_versions v ON v.hash=j.value "
                      "ORDER BY j.key", (json.dumps(versions),))
    atoms = {eid: json.loads(payload) for eid, payload in rows if payload is not None}
    if atoms.keys() != versions.keys():
        raise ValueError("frozen evidence version missing from library")
    return atoms


def reviewed_candidates(root, plan):
    """Every atom a frozen shared selection reviewed, excluded ones included."""
    with closing(storage.open_library(Path(root)/"research.db")) as db:
        return candidate_atoms(db, plan["candidate_versions"])


def selection_choices(root, project_id):
    """Frozen selections in this library that the project's current selection can be compared with."""
    with closing(storage.open_library(Path(root)/"research.db")) as db:
        choices = []
        for item in list_projects(db):
            state = read_state(db, item["id"])
            for number, run in reversed(list(enumerate(runs(db, item["id"]), 1))):
                if item["id"] == project_id and run == state.get("catalog_run"):
                    continue
                choices.append(dict(project_id=item["id"], name=item["name"], run=run, number=number,
                                    current=run == state.get("catalog_run"),
                                    service=state.get("selection_services", {}).get(run)))
    return choices


def compare_selections(root, base, current):
    """Diff two frozen selections given as (project_id, run): what the current one added, dropped or re-classified."""
    plans = [read_selection(root, project_id, run)[0]["selection"] for project_id, run in (base, current)]
    versions = {**plans[0]["candidate_versions"], **plans[1]["candidate_versions"]}
    with closing(storage.open_library(Path(root)/"research.db")) as db:
        candidates = candidate_atoms(db, versions)
    return selection.selection_diff(*plans, candidates), candidates, {**plans[0]["books"], **plans[1]["books"]}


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
        return _read_selection(db,root,project_id,folder_for(root,project_id),run,row[0])


def _read_selection(db,root,project_id,folder,run,audit_hash):
    if not (folder/"output"/run).is_dir():
        library_artifacts.materialize(db,root,project_id,folder,run=run)
    verified = retrieve.read_publication(folder,run)
    actual = {v for (v,) in db.execute("SELECT version_hash FROM selections WHERE project_id=? AND run_id=?",
                                      (project_id,run))}
    return check_selection_references(verified, audit_hash, actual)


def check_selection_references(verified, audit_hash, actual):
    if verified[3] != audit_hash:
        raise ValueError("selection publication does not match database")
    if actual != {verified[0]["candidate_versions"][eid] for eid in verified[2]}:
        raise ValueError("selection references do not match database")
    return verified


def read_state(db,project_id):
    project(db,project_id)
    row = db.execute("SELECT payload FROM project_states WHERE project_id=?",(project_id,)).fetchone()
    if row is None:
        raise ValueError("project state missing")
    return json.loads(row[0])


def save_state(db,project_id,state):
    storage.require_transaction(db)
    db.execute("INSERT INTO project_states VALUES (?,?) ON CONFLICT(project_id) DO UPDATE SET payload=excluded.payload",
               (project_id,storage.encode(state)))


RESEARCH_JOBS = {"synthesis_queued","publish_queued","analysis_explore_queued",
                 "analysis_focus_queued","analysis_execute_queued"}
BACKGROUND_JOBS = RESEARCH_JOBS | {SELECTION_JOB}
AI_JOBS = (RESEARCH_JOBS & jobs_mod.AI_JOBS) | {SELECTION_JOB}


def queue_job(root,project_id,revision,phase,**updates):
    """Persist the requested phase first, so every page shows the queued job instead of a stale block."""
    folder = folder_for(root,project_id)
    folder.mkdir(parents=True,exist_ok=True)
    with projects_mod.project_lock(folder,timeout=5), closing(storage.open_library(Path(root)/"research.db")) as db:
        state = read_state(db,project_id)
        if state["revision"] != revision:
            raise ValueError("project has changed; refresh first")
        allowed = BACKGROUND_JOBS | {"evidence_review"}
        if state["phase"] == "blocked" and state.get("retry") == SELECTION_JOB:
            allowed |= {state["selection_request"]["return_phase"]}
        if phase not in allowed:
            raise ValueError("unsupported shared research phase")
        if phase in RESEARCH_JOBS and not state.get("catalog_run"):
            raise ValueError("select evidence before starting research")
        if phase == "synthesis_queued" and (feedback := updates.get("feedback", state.get("feedback"))):
            if not (folder / "output").is_dir():
                library_artifacts.materialize(db, root, project_id, folder)
            projects_mod.check_synthesis_feedback(folder, feedback)
        jobs_mod.reset_execution(state, phase, updates)
        state.update(updates)
        for field in jobs_mod.ERROR_FIELDS:
            state.pop(field,None)
        state.update(phase=phase,revision=revision+1)
        with storage.transaction(db):
            save_state(db,project_id,state)
        return state


def set_ai_service(root,project_id,revision,provider,ai_settings):
    """Change the service later runs use; a paused run switches through its resume action instead."""
    folder = folder_for(root,project_id)
    folder.mkdir(parents=True,exist_ok=True)
    with projects_mod.project_lock(folder,timeout=5), closing(storage.open_library(Path(root)/"research.db")) as db:
        state = read_state(db,project_id)
        if state["revision"] != revision:
            raise ValueError("project has changed; refresh first")
        state.update(provider=provider,ai_settings=projects_mod.resolve_ai_settings(provider,ai_settings),
                     revision=revision+1)
        with storage.transaction(db):
            save_state(db,project_id,state)


def queue_selection(root,project_id,state,scope,confirmation):
    _check_scope(scope,confirmation)
    with closing(storage.open_library(Path(root)/"research.db")) as db:
        db.execute("BEGIN")
        head = list(library_changes.head(db))
        versions = search.query_library_versions(db, **scope)
    return queue_job(root,project_id,state["revision"],SELECTION_JOB,
                     selection_request=dict(scope=scope,confirmation=confirmation,return_phase=state["phase"],
                                            head=head, versions=versions))


def execute_job(root,project_id,revision,*,api_key=None,generate=None,progress=None):
    """Run the queued job once as the single writer; failures block the project with their cause."""
    root = Path(root).resolve()
    folder = folder_for(root,project_id)
    with projects_mod.project_lock(folder,timeout=5), closing(storage.open_library(root/"research.db")) as db:
        state = read_state(db,project_id)
        phase = state["phase"]
        if state["revision"] != revision or phase not in BACKGROUND_JOBS:
            return state
        run = None
        try:
            if generate is None and phase in AI_JOBS:
                generate = jobs_mod.job_generator(state,api_key,compact=phase != SELECTION_JOB,progress=progress)
            if phase == SELECTION_JOB:
                request = state["selection_request"]
                _select(db,root,folder,project_id,request["scope"],request["confirmation"],generate,
                        run_head=request["head"], frozen_versions=request.get("versions"), progress=progress)
                return read_state(db,project_id)
            # Restore the selected run and previous drafts/results only as needed.
            if not (folder/"output").is_dir():
                library_artifacts.materialize(db,root,project_id,folder)
            if phase.startswith("analysis_"):
                retrieve_run = state["analysis_request"]["retrieve_run"]
                run = state["analysis_run"]
            else:
                retrieve_run = state.get("retrieve_run",state["catalog_run"])
                run = state.get("synth_run")
            read_selection(root,project_id,retrieve_run)
            jobs_mod.JOBS[phase](folder,state,generate)
        except Exception as exc:
            jobs_mod.block_job(state,phase,exc,api_key)
        if progress:
            jobs_mod.add_calls(state, progress.calls)
            state["reused_steps"] = progress.reused
        state["revision"] = revision+1
        with library_artifacts.transaction(db, root) as touched:
            if read_state(db,project_id)["revision"] != revision:
                raise ValueError("project changed during research")
            if run:
                library_artifacts.capture_run(db,root,project_id,folder,run,touched)
            save_state(db,project_id,state)
        return state


def run_job(root,project_id,revision,phase,*,api_key=None,generate=None,**updates):
    """Queue and run one job synchronously (scripts and tests); the app runs execute_job in the background."""
    state = queue_job(root,project_id,revision,phase,**updates)
    return execute_job(root,project_id,state["revision"],api_key=api_key,generate=generate)


def restore_project(root,project_id):
    folder = folder_for(root,project_id)
    folder.mkdir(parents=True,exist_ok=True)
    with projects_mod.project_lock(folder,timeout=5), closing(storage.open_library(Path(root)/"research.db")) as db:
        state = read_state(db,project_id)
        library_artifacts.materialize(db,root,project_id,folder)
        return state


def delete(root, project_id, revision):
    """Remove only this project's application records, never library evidence."""
    folder = folder_for(root, project_id)
    folder.parent.mkdir(parents=True, exist_ok=True)
    with projects_mod.project_lock(folder, timeout=5), projects_mod.project_lock(folder, "credential", timeout=5):
        with closing(storage.open_library(Path(root) / "research.db")) as db, library_artifacts.transaction(db, root) as touched:
            if read_state(db, project_id)["revision"] != revision:
                raise ValueError("project changed; refresh before deleting")
            touched.update(row[0] for row in db.execute("SELECT hash FROM project_files WHERE project_id=?", (project_id,)))
            db.execute("DELETE FROM projects WHERE id=?", (project_id,))
        if folder.exists():
            shutil.rmtree(folder)
