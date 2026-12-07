"""Repeatable real-model acceptance on the same three-document baseline."""
import argparse,os,json,threading,time,secrets,shutil,sys
from pathlib import Path
from contextlib import closing
from tempfile import TemporaryDirectory
from uuid import uuid4
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research_app import workflow as app, storage, library_ingest as intake, library_projects as projects
from streamlit.testing.v1 import AppTest
key=os.environ["DEEPSEEK_API_KEY"]
if not key:
    raise SystemExit("Missing configured repository secret DEEPSEEK_API_KEY")
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument("output",type=Path)
parser.add_argument("--skip-analysis",action="store_true")
parser.add_argument("--require-table",action="store_true",help="Require a published comparison table")
args=parser.parse_args()
out=args.output.resolve()
out.mkdir(parents=True)
lock=threading.Lock()
calls=[]
stages=[]
phase="prepare"
original=app.host.requests.Session.post
def observed(session,url,*args,**kwargs):
    if url!=app.host.API_URL:
        return original(session,url,*args,**kwargs)
    started=time.monotonic()
    row={"stage":phase,"model":kwargs.get("json",{}).get("model")}
    try:
        response=original(session,url,*args,**kwargs)
        row["http"]=response.status_code
        if response.status_code==200:
            data=response.json()
            row["usage"]=data.get("usage",{})
            row["finish"]=data.get("choices",[{}])[0].get("finish_reason")
            if phase=="synthesis-generate-and-review" or phase.startswith("analysis-"):
                prompt=kwargs["json"]["messages"][0]["content"]
                content=data["choices"][0]["message"].get("content","")
                row["prompt_prefix"]=prompt[:240]
                row["response_content"]=content
                payload=json.loads(kwargs["json"]["messages"][1]["content"])
                if isinstance(payload,dict):
                    for field in ("validation_feedback","rejected_repair"):
                        if payload.get(field):
                            row[field]=str(payload[field])[:2000]
        return response
    finally:
        row["seconds"]=round(time.monotonic()-started,2)
        with lock:
            calls.append(row)
            print("LIVE_API "+json.dumps(row,ensure_ascii=False),flush=True)
app.host.requests.Session.post=observed
def step(label,fn):
    global phase
    phase=label
    begin=time.monotonic()
    before=len(calls)
    row={"stage":label}
    print("LIVE_START "+label,flush=True)
    try:
        result=fn()
        row["status"]="passed"
        return result
    except Exception as exc:
        row["status"]="failed"
        row["error"]=str(exc).replace(key,"[REDACTED]")[:3000]
        raise
    finally:
        row.update(seconds=round(time.monotonic()-begin,2),calls=len(calls)-before)
        stages.append(row)
        print("LIVE_STAGE "+json.dumps(row,ensure_ascii=False),flush=True)
def check(state,expected):
    assert state["phase"]==expected,(state["phase"],state.get("error"))
    return state
def run():
    # Public-source excerpts already maintained by this repository; synthetic unrelated control.
    from live_increment_profile import CASES
    def source(index):
        date,publisher,url,quote,*_=CASES[index]
        release={0:"advance estimate",1:"second estimate"}.get(index,"estimate")
        body=f"Title: US GDP {release} ({publisher})\nPublisher: {publisher}\nDate: {date}\nURL: {url}\n\n{quote}.\n"
        return f"gdp-{date}.txt",body.encode()
    objective="依据已入库资料，比较美国2025年第一季度实际GDP年化增速初值与修正值，说明变化及其证据局限，不引入外部事实。"
    if args.require_table:
        objective += " 必须用对照表呈现两次估计的年化增速，并在正文说明差异。"
        print("LIVE_TABLE_REQUIRED",flush=True)
    with TemporaryDirectory() as scratch:
        root=Path(scratch)/"unified"
        os.environ.update(RESEARCH_DATA_DIR=scratch,RESEARCH_LOCAL_DEV="1",RESEARCH_LOCAL_KEY=secrets.token_hex(32))
        credential=os.environ["RESEARCH_LOCAL_KEY"]
        settings={"model_name":app.host.MODEL,"reasoning_effort":"none"}
        def ingest(label,uploads):
            folder,duplicates=step(label+"/initialize",lambda:intake.initialize_batch(root,uploads,provider="deepseek",api_key=key,credential_secret=credential,ai_settings=settings))
            assert folder and not duplicates
            state=app.read_project(folder)
            # Test harness acts as reviewer of extracted bibliographic data, without inventing fields.
            for book in state["books"].values():
                book["confirmed"]=True
            assert app.extraction_readiness(state)==([],{}),app.extraction_readiness(state)
            state.update(phase="retrieve_queued",retrieve_run=uuid4().hex,feedback=[],correct=[],frozen_books=state["books"])
            app.save(folder/"state.json",state)
            def extract():
                app.work_once(folder,key,expected_revision=state["revision"])
                verified=check(app.read_project(folder),"evidence_review")
                plan,audit,atoms,_=app.retrieve.read_publication(folder,verified["catalog_run"],allow_selection=False)
                assert atoms and audit["status"] in {"passed","provisional"}
                print("LIVE_EVIDENCE "+json.dumps({"batch":label,"atoms":len(atoms),"audit":audit["status"],"documents":len(plan["jobs"])},ensure_ascii=False),flush=True)
                shutil.copytree(folder/"output"/verified["catalog_run"],out/label)
                return verified
            verified=step(label+"/extract-and-review",extract)
            def publish():
                count=intake.publish_batch(root,folder,app.job_generator(verified,key,compact=False))
                assert count==len(uploads),(count,len(uploads))
                intake.finish_committed_batches(root)
                assert not folder.exists()
                assert not (root/"sources").exists()
                with closing(storage.open_library(root/"research.db")) as db:
                    rows=db.execute("SELECT json_extract(payload,'$.relation'),count(*) FROM increments GROUP BY 1").fetchall()
                    print("LIVE_LIBRARY "+json.dumps({"sources":db.execute("SELECT count(*) FROM sources").fetchone()[0],"atoms":len(storage.current_atoms(db)),"relations":dict(rows)},ensure_ascii=False),flush=True)
            step(label+"/increment-and-commit",publish)
        ingest("batch1",[source(0),("control.txt","Title: Synthetic unrelated test\nPublisher: Test fixture\n\nThe library opens on Monday. The reading room has blue chairs.\n".encode())])
        ingest("batch2",[source(1)])
        def check_increments():
            with closing(storage.open_library(root/"research.db")) as db:
                rows=db.execute("SELECT v.payload,i.payload FROM atom_versions v JOIN increments i ON i.target_hash=v.hash").fetchall()
                atoms=[(json.loads(a),json.loads(i)) for a,i in rows]
                revisions=[row for atom,row in atoms if "0.2" in atom.get("quote","") and atom.get("value") is not None]
                assert revisions, "revised GDP evidence missing"
                assert any(row["relation"]=="correction" for row in revisions), ("GDP revision misclassified",revisions)
                assert not any(row["relation"]=="corroboration" for _,row in atoms), "same-origin or unrelated data treated as independent corroboration"
                print("LIVE_INCREMENT_GOLD "+json.dumps({"revisions":revisions},ensure_ascii=False),flush=True)
        step("increment-semantic-check",check_increments)
        def dedup():
            before=len(calls)
            folder,duplicates=intake.initialize_batch(root,[source(0)],provider="deepseek",api_key=key,credential_secret=credential,ai_settings=settings)
            assert folder is None and len(duplicates)==1 and len(calls)==before
        step("duplicate-no-ai",dedup)
        pid=step("create-project",lambda:projects.create(root,"美国GDP修正研究",objective,provider="deepseek",ai_settings=settings))
        folder=projects.folder_for(root,pid)
        def state():
            with closing(storage.open_library(root/"research.db")) as db:
                return projects.read_state(db,pid)
        def select():
            run,verified=projects.select(root,pid,{},"测试研究者确认全库范围",app.job_generator(state(),key,compact=False))
            plan,audit,atoms,_=verified
            assert plan["scope"]=={} and atoms
            assert all("control" not in atom["summary"].lower() and "blue chairs" not in atom["quote"].lower() and "opens on Monday" not in atom["quote"] for atom in atoms.values())
            assert any("0.3" in atom["quote"] for atom in atoms.values()),"initial GDP estimate missing"
            assert any("0.2" in atom["quote"] for atom in atoms.values()),"revised GDP estimate missing"
            with closing(storage.open_library(root/"research.db")) as db:
                assert len(plan["candidate_versions"])==len(storage.current_atoms(db))
                assert len(storage.selected_atoms(db,pid,run))==len(atoms)
            print("LIVE_SELECTION "+json.dumps({"candidates":len(plan["candidate_versions"]),"selected":len(atoms),"audit":audit["status"]}),flush=True)
            shutil.copytree(folder/"output"/run,out/"selection")
            return run
        run=step("full-library-semantic-selection",select)
        def reuse():
            before=len(calls)
            second,verified=projects.select(root,pid,{},"测试研究者确认全库范围",app.job_generator(state(),key,compact=False))
            assert len(calls)==before
            return second
        run=step("selection-reuse-no-ai",reuse)
        task=app.synthesize.task_config(dict(objective=objective,language="zh-CN",methods=["thematic","comparative"],scope_confirmation="测试研究者确认冻结证据范围"))
        def job(stage,expected,**updates):
            return check(projects.run_job(root,pid,state()["revision"],stage,api_key=key,**updates),expected)
        sr="live-synthesis"
        step("synthesis-generate-and-review",lambda:job("synthesis_queued","draft_review",synth_run=sr,task=task,retrieve_run=run,synthesis_selection=None,feedback=[]))
        step("synthesis-publish",lambda:job("publish_queued","published"))
        def verify_synthesis():
            report=app.common.unseal(app.common.read_json(folder/"output"/sr/"synthesis.json"))
            _,_,selected,_=projects.read_selection(root,pid,run)
            used={eid for unit in report["units"] for eid in unit["evidence_ids"]}
            for value in ("0.3","0.2"):
                assert any(eid in used and value in atom["quote"] for eid,atom in selected.items()), ("missing in synthesis",value)
            assert not report["review"]["unresolved"]
            assert report["audit"]["status"] in {"passed","provisional"}
            if args.require_table:
                markdown=(folder/"output"/sr/"synthesis.md").read_text(encoding="utf-8")
                table_rows=[line for line in markdown.splitlines() if line.startswith("|") and line.endswith("|")]
                assert all(any(value in row for row in table_rows) for value in ("0.3","0.2")), "requested comparison table missing either estimate"
                print("LIVE_TABLE_VERIFIED "+json.dumps({"rows":len(table_rows),"values":["0.3","0.2"]}),flush=True)
            shutil.copytree(folder/"output"/sr,out/"synthesis")
        step("synthesis-verify-content",verify_synthesis)
        if not args.skip_analysis:
            ar="live-analysis"
            request=dict(retrieve_run=run,synthesis_run=sr,task=dict(objective=objective,language="zh-CN",scope_confirmation="测试研究者确认冻结证据范围"),selection=None)
            step("analysis-discovery",lambda:job("analysis_explore_queued","analysis_review",analysis_run=ar,analysis_request=request,analysis_revision=0,analysis_reply=None))
            for i in range(4):
                _,research,_=app.analyze.context(folder,ar)
                if research["proposal"] and not research["next_question"]:
                    break
                reply="采用描述性比较与来源核对，比较两个发布时点的年化GDP估计，区分修正和独立佐证；只用已冻结证据，不作因果推断或预测。若证据不足直接说明，不再扩展研究范围。"
                step("analysis-dialogue-"+str(i+1),lambda:job("analysis_focus_queued","analysis_review",analysis_revision=research["revision"],analysis_reply=reply))
            else:
                _,research,_=app.analyze.context(folder,ar)
                assert research["proposal"] and not research["next_question"],"analysis dialogue did not converge within four replies"
            step("analysis-execute-and-publish",lambda:job("analysis_execute_queued","analysis_published",analysis_revision=research["revision"]))
            checked=app.analyze.verify(folder,ar)
            assert checked["status"] in {"passed","provisional"}
            final,_=app.analyze.paths(folder,ar)
            shutil.copytree(final,out/"analysis")
        def restore():
            previous=state()
            shutil.rmtree(folder)
            assert projects.restore_project(root,pid)==previous
            projects.read_selection(root,pid,run)
            if args.skip_analysis:
                assert previous["phase"]=="published"
                snapshot,evidence=app.synthesize.upstream(folder,run)
                assert app.synthesize._reuse(folder,run,sr,task,verified=(snapshot,evidence))["status"] in {"passed","provisional"}
            else:
                assert app.analyze.verify(folder,ar)==checked
            ui=AppTest.from_file(str(app.ROOT/"streamlit_app.py"),default_timeout=30).run()
            assert not ui.exception
            ui.button(key="shared-open-"+pid).click().run()
            assert not ui.exception
            assert any(tab.label=="情报分析" for tab in ui.tabs)
            print("LIVE_FINAL "+json.dumps({"analysis_skipped":args.skip_analysis,"project_phase":previous["phase"]},ensure_ascii=False),flush=True)
        step("persistent-restore-and-ui",restore)

try:
    run()
finally:
    summary={"analysis_skipped":args.skip_analysis,"table_required":args.require_table,"stages":stages,"calls":calls,"total_calls":len(calls),"tokens":sum(x.get("usage",{}).get("total_tokens",0) for x in calls),"passed":bool(stages) and stages[-1]["stage"]=="persistent-restore-and-ui" and all(x["status"]=="passed" for x in stages)}
    comparable={row["stage"] for row in stages if row["stage"] in {"batch1/initialize","batch1/extract-and-review","batch1/increment-and-commit","batch2/initialize","batch2/extract-and-review","batch2/increment-and-commit","full-library-semantic-selection","synthesis-generate-and-review"}}
    summary["comparable"]={"calls":sum(row["stage"] in comparable for row in calls),"tokens":sum(row.get("usage",{}).get("total_tokens",0) for row in calls if row["stage"] in comparable),"seconds":sum(row["seconds"] for row in stages if row["stage"] in comparable),"stages":sorted(comparable)}
    (out/"metrics.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding="utf-8")
    print("LIVE_SUMMARY "+json.dumps({k:v for k,v in summary.items() if k!="calls"},ensure_ascii=False),flush=True)
