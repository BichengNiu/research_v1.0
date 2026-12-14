"""Real Synthesize acceptance against an already sealed shared selection."""
import argparse
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic

from live_common import ai_settings, observe_posts, require_key
from research_app import jobs as jobs_mod
from research_core import common
from research_app import host
from research_app.stages.synthesis import pipeline as pipeline_mod
from research_core import retrieve


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--trials", type=int, default=1)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    key = require_key("Configured model key and positive trial count required")
    if args.trials < 1:
        raise ValueError("Configured model key and positive trial count required")
    lock = Lock()
    calls = []

    def record(row):
        with lock:
            calls.append(row)

    original = observe_posts(lambda kwargs: {"prompt": kwargs["json"]["messages"][0]["content"][:100]}, record)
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
                    plan, audit, evidence, audit_hash = retrieve.read_publication(folder, final.name)
                    assert audit["status"] in {"passed", "provisional"} and evidence
                    result.update(evidence=len(evidence), selection_hash=audit_hash,
                                  evidence_hash=audit["files"]["evidence.jsonl"])
                    task = dict(objective=plan["objective"], language="zh-CN",
                                methods=["thematic", "comparative"],
                                scope_confirmation=plan["scope_confirmation"])
                    state = dict(retrieve_run=final.name, synth_run="live-synthesis",
                                 task=task, feedback=[], frozen_books=plan["books"], history=[],
                                 phase="synthesis_queued", provider="deepseek",
                                 ai_settings=ai_settings())
                    pipeline_mod.synthesis_job(folder, state, jobs_mod.job_generator(state, key, compact=False))
                    assert state["phase"] == "draft_review", state.get("error")
                    result["generation_seconds"] = monotonic() - begin
                    pipeline_mod.publish(folder, state, None)
                    report = common.unseal(common.read_json(
                        folder / "output" / state["synth_run"] / "synthesis.json"))
                    assert report["audit"]["status"] in {"passed", "provisional"}
                    assert not report["review"]["unresolved"]
                    assert report["audit"]["disposition_coverage"] == 1
                    before = len(calls)
                    pipeline_mod.synthesis_job(folder, state, jobs_mod.job_generator(state, key, compact=False))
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
        host.requests.Session.post = original
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
