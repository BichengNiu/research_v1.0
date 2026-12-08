"""Real Synthesize acceptance against an already sealed shared selection."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research_app import workflow as app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--trials", type=int, default=1)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    key = os.environ["DEEPSEEK_API_KEY"]
    if not key or args.trials < 1:
        raise ValueError("Configured model key and positive trial count required")
    original = app.host.requests.Session.post
    lock = Lock()
    calls = []

    def observe(session, url, *pos, **kwargs):
        if url != app.host.API_URL:
            return original(session, url, *pos, **kwargs)
        request = kwargs["json"]
        start = monotonic()
        row = {"prompt": request["messages"][0]["content"][:100]}
        try:
            response = original(session, url, *pos, **kwargs)
            row["http"] = response.status_code
            if response.status_code == 200:
                data = response.json()
                row["usage"] = data.get("usage", {})
                row["finish"] = data.get("choices", [{}])[0].get("finish_reason")
            return response
        finally:
            row["seconds"] = monotonic() - start
            with lock:
                calls.append(row)

    app.host.requests.Session.post = observe
    failed = 0
    try:
        for trial in range(1, args.trials + 1):
            calls.clear()
            begin = monotonic()
            result = {"trial": trial, "status": "failed"}
            try:
                with TemporaryDirectory() as scratch:
                    folder = Path(scratch)
                    final = folder / "output" / "frozen-selection"
                    shutil.copytree(args.selection, final)
                    plan, audit, evidence, audit_hash = app.retrieve.read_publication(folder, final.name)
                    assert audit["status"] in {"passed", "provisional"} and evidence
                    result.update(evidence=len(evidence), selection_hash=audit_hash,
                                  evidence_hash=audit["files"]["evidence.jsonl"])
                    task = dict(objective=plan["objective"], language="zh-CN",
                                methods=["thematic", "comparative"],
                                scope_confirmation=plan["scope_confirmation"])
                    state = dict(retrieve_run=final.name, synth_run="live-synthesis",
                                 task=task, feedback=[], frozen_books=plan["books"], history=[],
                                 phase="synthesis_queued", provider="deepseek",
                                 ai_settings={"model_name": app.host.MODEL, "reasoning_effort": "none"})
                    app.synthesis_job(folder, state, app.job_generator(state, key, compact=False))
                    assert state["phase"] == "draft_review", state.get("error")
                    result["generation_seconds"] = monotonic() - begin
                    app.publish(folder, state, None)
                    report = app.common.unseal(app.common.read_json(
                        folder / "output" / state["synth_run"] / "synthesis.json"))
                    assert report["audit"]["status"] in {"passed", "provisional"}
                    assert not report["review"]["unresolved"]
                    assert report["audit"]["disposition_coverage"] == 1
                    before = len(calls)
                    app.synthesis_job(folder, state, app.job_generator(state, key, compact=False))
                    assert len(calls) == before and state["phase"] == "published"
                    result.update(status="passed", audit=report["audit"])
            except Exception as exc:
                failed += 1
                result["error"] = str(exc).replace(key, "[REDACTED]")[:3000]
            finally:
                stages = {}
                for row in calls:
                    stage = row["prompt"].split(". ", 1)[0]
                    aggregate = stages.setdefault(stage, {"calls": 0, "tokens": 0})
                    aggregate["calls"] += 1
                    aggregate["tokens"] += row.get("usage", {}).get("total_tokens", 0)
                result.update(seconds=monotonic()-begin, calls=len(calls),
                              tokens=sum(row.get("usage", {}).get("total_tokens", 0) for row in calls),
                              stages=stages, api=list(calls))
                (args.output / f"trial-{trial}.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                print("FROZEN_SYNTHESIS " + json.dumps({k:v for k,v in result.items() if k != "api"},
                                                       ensure_ascii=False), flush=True)
    finally:
        app.host.requests.Session.post = original
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
