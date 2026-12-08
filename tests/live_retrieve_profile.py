"""Real-model Retrieve, selection and Synthesize profile on the long Word fixture.

Offline reproduction: RESEARCH_MODEL_CASSETTE=replay:<artifact>/model-cassette.jsonl
DEEPSEEK_API_KEY=replay LIVE_TOKEN_BUDGET=0 python tests/live_retrieve_profile.py
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import json, os, secrets, threading, time
from pathlib import Path
from contextlib import closing
import shutil
from tempfile import TemporaryDirectory
from functools import wraps
from research_app import workflow as app, library_ingest as intake, library_projects as projects, storage
from word_fixture import word_fixture

import itertools, uuid
# Deterministic folder and project IDs: source paths, and evidence IDs derived from them,
# must be identical in a recorded run and its offline replay.
_ids = itertools.count(1)
for module in (app, intake, projects):
    module.uuid4 = lambda: uuid.UUID(int=next(_ids))

key = os.environ["DEEPSEEK_API_KEY"]
if not key:
    raise SystemExit("Missing API secret")
out = Path("live-profile").resolve()
out.mkdir()
calls, spans = [], []
lock = threading.Lock()
local = threading.local()
t0 = time.monotonic()
phase = "initialization"
status = "failed"
folder = None
results = {}
def emit(kind, **fields):
    print("LIVE_PROFILE " + json.dumps(dict(kind=kind, **fields), ensure_ascii=False), flush=True)
def measured(module, name, label):
    original = getattr(module, name)
    @wraps(original)
    def wrapper(*args, **kwargs):
        begin = time.monotonic()
        ok = False
        try:
            result = original(*args, **kwargs)
            ok = True
            return result
        finally:
            row = dict(stage=label, start=begin-t0, end=time.monotonic()-t0, ok=ok)
            with lock:
                spans.append(row)
            emit("stage", **row)
    setattr(module, name, wrapper)
for module, name, label in [
    (app, "initial_scan", "metadata_scan"),
    (app, "bibliography", "bibliography"),
    (app, "candidate_pass", "first_pass_wall"),
    (app, "review_atoms", "review_wall"),
    (app.retrieve, "plan", "parse_and_plan"),
    (app.retrieve, "commit", "document_commit"),
    (app.retrieve, "finish", "catalog_finish"),
    (app.retrieve, "read_publication", "read_verify_publication"),
]:
    measured(module, name, label)

original_model = app.host.model
@wraps(original_model)
def observed_model(instructions, payload, **kwargs):
    if instructions == app.EXTRACT_PROMPT or ("taxonomy" in payload and "first" not in payload):
        label = "extract"
    elif instructions == app.REVIEW_PROMPT or ("taxonomy" in payload and "first" in payload):
        label = "review"
    elif "bibliographic metadata" in instructions:
        label = "bibliography"
    elif phase in {"shared_ingest", "selection", "synthesis"}:
        label = phase
    else:
        raise AssertionError("Non-Retrieve model request in topic-free profile")
    if phase in {"initialization", "catalog", "reuse"}:
        assert "objective" not in payload and "topic" not in payload
    feedback = bool(payload.get("validation_feedback") or payload.get("coverage_feedback") or payload.get("fix"))
    local.label = label + ("_repair" if feedback else "")
    local.targets = len(payload.get("target", payload.get("chunks", payload.get("atoms", []))))
    try:
        return original_model(instructions, payload, **kwargs)
    finally:
        local.label = "other"
app.host.model = observed_model
original_post = app.host.requests.Session.post
@wraps(original_post)
def observed_post(self, url, *args, **kwargs):
    if url != app.host.API_URL:
        return original_post(self, url, *args, **kwargs)
    begin = time.monotonic()
    row = dict(stage=getattr(local, "label", "other"), targets=getattr(local, "targets", 0),
               start=begin-t0, model=kwargs.get("json", {}).get("model"))
    try:
        response = original_post(self, url, *args, **kwargs)
        row["http"] = response.status_code
        if response.status_code == 200:
            data = response.json()
            row["usage"] = data.get("usage", {})
            row["returned_model"] = data.get("model")
            row["finish"] = data.get("choices", [{}])[0].get("finish_reason")
        return response
    except Exception as exc:
        row["error_type"] = type(exc).__name__
        raise
    finally:
        row["end"] = time.monotonic()-t0
        row["seconds"] = row["end"]-row["start"]
        with lock:
            calls.append(row)
        emit("api", **row)
app.host.requests.Session.post = observed_post

def step(label, fn):
    begin = time.monotonic()
    try:
        return fn()
    finally:
        row = dict(stage=label, start=begin-t0, end=time.monotonic()-t0)
        spans.append(row)
        emit("wall", **row)

def run():
    global folder, phase, status
    fixtures = app.ROOT / "tests" / "fixtures"
    adapters = app.common.read_json(fixtures / "word-visuals.json")
    source, raw = word_fixture()  # by content hash: the Word file name never matters
    with TemporaryDirectory() as scratch:
        os.environ["RESEARCH_DATA_DIR"] = scratch
        root = Path(scratch) / "unified"
        settings = {"model_name": app.host.MODEL, "reasoning_effort": "none"}
        folder, duplicates = step("initialization_total", lambda: intake.initialize_batch(
            root, [(Path(source).name, raw)], provider="deepseek", api_key=key,
            credential_secret=secrets.token_hex(32), ai_settings=settings))
        assert folder and not duplicates
        state = app.read_project(folder)
        actual_source, = [x["source"] for x in state["sources"]]
        book = state["books"][actual_source]
        app.validate_visual_confirmation(folder, state, actual_source, adapters[source])
        results["preparation"] = dict(
            image_count=len(book["images"]), historical_image_fixture=True,
            bibliography_auto_confirmed=book["confirmed"], metadata_fields=list(book["fields"]))
        emit("preparation", **results["preparation"])
        # Test-only equivalent of human confirmation; no invented bibliographic fields.
        state["adapters"] = {actual_source: adapters[source]}
        book["confirmed"] = True
        state.update(phase="retrieve_queued", retrieve_run="live-catalog", feedback=[], correct=[], frozen_books=state["books"])
        assert app.extraction_readiness(state) == ([], {})
        app.save(folder / "state.json", state)
        generate = app.job_generator(state, key)
        phase = "catalog"
        try:
            step("retrieve_total", lambda: app.retrieve_job(folder, state, generate))
            plan, audit, atoms, _ = step("catalog_verify", lambda: app.retrieve.read_publication(folder, "live-catalog"))
            results["catalog"] = dict(status=audit["status"], evidence=len(atoms), jobs=len(plan["jobs"]),
                                     progress=state.get("progress"))
            emit("catalog", status=audit["status"], evidence=len(atoms), jobs=len(plan["jobs"]))
            # Historical anchors are a regression reference, not independent semantic gold.
            import re
            def numeric_anchor(row):
                loc = row["location"]
                match = re.search(r"/chars (\d+)-\d+$", loc)
                offset = int(match[1])-1 if match else 0
                loc = loc[:match.start()] if match else loc
                start = offset + row["value_start"]
                return loc, start, start + len(row["value_literal"])
            historical = app.common.read_json(fixtures / "word-annotations.json")["evidence"]
            expected = {numeric_anchor(row) for row in historical if row.get("value") is not None}
            actual = {numeric_anchor(row) for row in atoms.values() if row.get("value") is not None}
            matched = sum(any(a[0] == h[0] and a[1] <= h[1] and h[2] <= a[2] for a in actual)
                          for h in expected)
            results["historical_numeric_anchors"] = dict(expected=len(expected), matched=matched,
                                                         published=len(actual))
            # Old annotations may include an adjacent qualifier in the literal.
            # Compare the same source occurrence, not an equivalent value elsewhere,
            # and require the qualifier to remain in the accepted record.
            by_anchor = [(numeric_anchor(row), app.validate.qualifier_kinds(str(row.get("qualifier") or "")))
                         for row in atoms.values() if row.get("value") is not None]
            normalized_matches, missing = set(), []
            for row in historical:
                if row.get("value") is None:
                    continue
                anchor = numeric_anchor(row)
                literal = row["value_literal"]
                tokens = list(app.validate.numeric_spans(dict(text=literal, kind="paragraph")))
                loc, start, end = anchor
                if len(tokens) == 1:
                    a, b, _ = tokens[0]
                    start, end = start + a, start + b
                required = app.validate.qualifier_kinds(literal)
                if any(loc == actual_loc and a <= start and end <= b and required <= qualifiers
                       for (actual_loc, a, b), qualifiers in by_anchor):
                    normalized_matches.add(anchor)
                else:
                    missing.append(dict(location=loc, start=start, end=end, literal=literal))
            results["historical_numeric_anchors"].update(
                qualifier_aware_matched=len(normalized_matches), unmatched=missing)
            emit("historical_numeric_anchors", **results["historical_numeric_anchors"])
            assert not missing, "historical numeric anchors missing or changed"
            assert audit["status"] != "blocked"
            assert state["phase"] == "evidence_review" and state["catalog_run"] == "live-catalog"
            assert "selection" not in plan
            assert all("relevance" not in atom for atom in atoms.values())
            phase = "reuse"
            before = len(calls)
            step("catalog_reuse", lambda: app.retrieve_job(folder, state, generate))
            results["reuse_calls"] = len(calls)-before
            assert results["reuse_calls"] == 0
            publications = [p.name for p in (folder / "output").iterdir() if p.is_dir() and not p.name.startswith(".")]
            assert publications == ["live-catalog"]
            results["topic_free"] = True
            shutil.copytree(folder / "output" / "live-catalog", out / "publications" / "live-catalog")
            app.save(folder / "state.json", state)
            phase = "shared_ingest"
            before = len(calls)
            assert step("shared_ingest", lambda: intake.publish_batch(
                root, folder, app.job_generator(state, key, compact=False))) == 1
            results["first_document_ingest_calls"] = len(calls) - before
            assert results["first_document_ingest_calls"] == 0
            intake.finish_committed_batches(root)
            assert not folder.exists()
            with closing(storage.open_library(root / "research.db")) as db:
                assert len(storage.current_atoms(db)) == len(atoms)
            phase = "selection"
            objective = "依据已入库的分析框架，综合与阿联酋经济、石油经济及相关经济机制有关的有效证据，保留数据口径、时间、归属、条件、不同判断和证据局限，不引入外部事实。"
            pid = projects.create(root, "真实长文档综合验收", objective, provider="deepseek", ai_settings=settings)
            project_folder = projects.folder_for(root, pid)
            def project_state():
                with closing(storage.open_library(root / "research.db")) as db:
                    return projects.read_state(db, pid)
            confirmation = "测试研究者确认完整资料库范围"
            def select():
                return projects.select(root, pid, {}, confirmation,
                                       app.job_generator(project_state(), key, compact=False))
            selected_run, selected = step("selection_total", select)
            selected_plan, selected_audit, selected_atoms, _ = selected
            assert selected_atoms and selected_audit["status"] in {"passed", "provisional"}
            assert set(selected_plan["candidate_versions"]) == set(atoms)
            before = len(calls)
            repeated_run, repeated = step("selection_reuse", select)
            assert repeated_run == selected_run and repeated == selected and len(calls) == before
            results["selection"] = dict(candidates=len(atoms), selected=len(selected_atoms), reuse_calls=0)
            shutil.copytree(project_folder / "output" / selected_run, out / "publications" / "selection")
            phase = "synthesis"
            task = app.synthesize.task_config(dict(objective=objective, language="zh-CN",
                methods=["thematic", "comparative"], scope_confirmation=confirmation))
            def job(stage, expected, **updates):
                result = projects.run_job(root, pid, project_state()["revision"], stage,
                                          api_key=key, **updates)
                assert result["phase"] == expected, (result["phase"], result.get("error"))
                return result
            synthesis_run = "live-synthesis"
            step("synthesis_total", lambda: job("synthesis_queued", "draft_review",
                 synth_run=synthesis_run, task=task, retrieve_run=selected_run, feedback=[]))
            step("synthesis_publish", lambda: job("publish_queued", "published"))
            report = app.common.unseal(app.common.read_json(project_folder / "output" / synthesis_run / "synthesis.json"))
            assert report["audit"]["status"] in {"passed", "provisional"}
            assert not report["review"]["unresolved"]
            used = {eid for unit in report["units"] for eid in unit["evidence_ids"]}
            assert used and used <= set(selected_atoms)
            results["synthesis"] = dict(status=report["audit"]["status"], units=len(report["units"]), evidence_used=len(used))
            shutil.copytree(project_folder / "output" / synthesis_run, out / "publications" / "synthesis")
            before = len(calls)
            shutil.rmtree(project_folder)
            step("restore", lambda: projects.restore_project(root, pid))
            snapshot, evidence = app.synthesize.upstream(project_folder, selected_run)
            verified = app.synthesize._reuse(project_folder, selected_run, synthesis_run, task, verified=(snapshot, evidence))
            assert verified["status"] in {"passed", "provisional"} and len(calls) == before
            results["restore_calls"] = 0
            status = "completed"
        finally:
            # Only frozen publications, not state, credentials or internal checkpoint data.
            for p in (folder / "output").glob("*"):
                if p.is_dir() and not p.name.startswith(".") and not (out / "publications" / p.name).exists():
                    shutil.copytree(p, out / "publications" / p.name)
            if status != "completed":
                results["progress"] = state.get("progress")
try:
    run()
except Exception as exc:
    results["failure"] = dict(phase=phase, type=type(exc).__name__, message=str(exc).replace(key, "[REDACTED]")[:3500])
    emit("failure", **results["failure"])
    raise
finally:
    tokens = sum(row.get("usage", {}).get("total_tokens", 0) for row in calls)
    summary = dict(status=status, elapsed=time.monotonic()-t0, tokens=tokens, calls=calls, spans=spans, results=results)
    (out / "metrics.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    emit("summary", status=status, elapsed=summary["elapsed"], tokens=tokens, calls=len(calls), results=results)
# Cost is an invariant; open AI review findings are disclosed in the draft, not a failure.
budget = int(os.environ["LIVE_TOKEN_BUDGET"])
if tokens > budget:
    raise SystemExit(f"token budget exceeded: {tokens} > {budget}")
