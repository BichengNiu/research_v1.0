"""Real Synthesize run (ChatGPT, gpt-6-luna low) on a sealed selection, recorded for byte-exact offline replay.

Usage: python tests/live_synthesis_baseline.py SOURCE_DATA OUTPUT --seal sha256:... [--trials N] [--cap N]
SOURCE_DATA holds unified/ with the sealed selection. OUTPUT must be outside SOURCE_DATA.
Every trial copies the source to a fresh OUTPUT/data<N>, records every model call to OUTPUT/cassette-<N>.jsonl (RESEARCH_MODEL_CASSETTE=record:<path> unless
the variable is already set), logs per-call timing to OUTPUT/calls.json, and writes OUTPUT/summary-<N>.json. The call cap counts all
trials together; a 401/402/429 or usage-limit message kills the running call and stops the batch.
Replay a trial offline with RESEARCH_MODEL_CASSETTE=replay:<cassette> and no API calls.
Then: python tests/synthesis_quality_metrics.py OUTPUT/data<N>/unified/projects/<id> <run> --calls OUTPUT/calls.json --stage trial<N>
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
MODEL, EFFORT = "gpt-6-luna", "low"
QUOTA = re.compile(r"usage[_ ]limit[_ ]reached|hit your usage limit|quota (?:is )?(?:exceeded|exhausted)"
                   r"|insufficient_quota|rate limit reached", re.I)
HTTP = re.compile(r"(?:\bHTTP(?:/\d(?:\.\d)?)?\s+|\b(?:status(?:\s+code)?|response|unexpected status|code|statusCode)"
                  r"[\s\x22:=]+)(401|402|429)\b|\b(401|402|429)\s+(?:Unauthorized|Payment Required|Too Many Requests)", re.I)


class Recorder:
    """Counts and times every Codex call, enforces the cap, and stops the whole batch on a quota or auth failure."""

    def __init__(self, path, cap):
        self.path, self.cap, self.stage, self.stop = path, cap, "setup", None
        self.calls = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
        self.lock, self.processes = threading.RLock(), set()
        self.run = subprocess.run

    def save(self):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.calls, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    def halt(self, reason):
        with self.lock:
            if self.stop is None:
                self.stop = reason
                print(json.dumps(dict(event="stop", reason=reason, count=len(self.calls))), flush=True)
            for process in self.processes:
                if process.poll() is None:
                    process.kill()

    def __call__(self, args, *positional, **kwargs):
        if not isinstance(args, list) or "exec" not in args or "--json" not in args:
            return self.run(args, *positional, **kwargs)
        from research_app import host
        with self.lock:
            if self.stop is None and len(self.calls) >= self.cap:
                self.halt(f"cap {self.cap}")
            if self.stop:
                raise host.ModelTransportError("halted: " + self.stop)
            assert args[args.index("--model") + 1] == MODEL and f'model_reasoning_effort="{EFFORT}"' in args
            body = kwargs["input"].split("\n\n", 1)[-1]
            row = dict(id=len(self.calls) + 1, stage=self.stage, started=time.time(),
                       head=body[:90].replace("\n", " "), prompt_chars=len(kwargs["input"]))
            self.calls.append(row)
            self.save()
            began = time.monotonic()
            process = subprocess.Popen(args, cwd=kwargs["cwd"], env=kwargs["env"], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                       errors="replace")
            self.processes.add(process)
        buffers = {"stdout": [], "stderr": []}

        def read(name):
            for line in getattr(process, name):
                buffers[name].append(line)
                if name == "stdout":
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if message.get("type") == "turn.completed" and isinstance(message.get("usage"), dict):
                        row["usage"] = {k: v for k, v in message["usage"].items() if isinstance(v, int)}
                    if message.get("type") not in {"error", "turn.failed", "warning"}:
                        continue
                match = HTTP.search(line)
                code = (match.group(1) or match.group(2)) if match else None
                if code or QUOTA.search(line):
                    row["stop_reason"] = "HTTP " + code if code else "usage limit"
                    self.halt(row["stop_reason"])

        readers = [threading.Thread(target=read, args=(name,), daemon=True) for name in buffers]
        for reader in readers:
            reader.start()

        def write():
            try:
                with process.stdin as stream:
                    stream.write(kwargs["input"])
            except OSError:
                pass
        threading.Thread(target=write, daemon=True).start()
        try:
            try:
                process.wait(timeout=kwargs["timeout"])
            except subprocess.TimeoutExpired:
                row["error"] = "timeout"
                process.kill()
                process.wait()
                raise
            finally:
                for reader in readers:
                    reader.join(timeout=3)
            return subprocess.CompletedProcess(args, process.returncode, "".join(buffers["stdout"]),
                                               "".join(buffers["stderr"]))
        finally:
            with self.lock:
                self.processes.discard(process)
                row.update(returncode=process.returncode, seconds=round(time.monotonic() - began, 3))
                self.save()
                print(json.dumps(dict(event="call", **{k: v for k, v in row.items() if k != "started"}),
                                 ensure_ascii=False), flush=True)


def trial(number, args, recorder):
    from research_app import library_projects as lp, storage

    from research_app import jobs as jobs_mod
    from research_app import projects as projects_mod
    data = args.output / f"data{number}"
    if data.exists():
        raise SystemExit(f"{data} already exists; every trial needs a fresh data directory")
    shutil.copytree(args.source, data, ignore=shutil.ignore_patterns("checkpoints", ".synthesize-*"))
    os.environ.update(RESEARCH_DATA_DIR=str(data), RESEARCH_LOCAL_DEV="1", RESEARCH_LOCAL_KEY=secrets.token_hex(32))
    if not args.preset_cassette:
        os.environ["RESEARCH_MODEL_CASSETTE"] = "record:" + str(args.output / f"cassette-{number}.jsonl")
    root = (projects_mod.data_root() / "unified").resolve()
    if not root.is_relative_to(data):
        raise SystemExit(f"{root} is outside the trial directory {data}")
    project = args.project or next(path.name for path in (root / "projects").iterdir() if path.is_dir())
    with closing(storage.open_library(root / "research.db")) as db:
        state = lp.read_state(db, project)
    frozen = state["catalog_run"]
    assert lp.read_selection(root, project, frozen)[3] == args.seal, "sealed selection does not match --seal"
    settings = projects_mod.resolve_ai_settings("chatgpt")
    assert settings == dict(model_name=MODEL, reasoning_effort=EFFORT), settings
    task = projects_mod.read(ROOT / "project" / "task.json")
    run, began, first = uuid4().hex, time.monotonic(), len(recorder.calls)
    recorder.stage = f"trial{number}"
    queued = lp.queue_job(root, project, state["revision"], "synthesis_queued", retrieve_run=frozen, synth_run=run,
                          task=task, feedback=[], frozen_books=state["frozen_books"], provider="chatgpt",
                          ai_settings=settings)
    done = lp.execute_job(root, project, queued["revision"], progress=jobs_mod.JobProgress())
    summary = dict(trial=number, run=run, project=project, data=str(data), phase=done["phase"],
                   cassette=os.environ["RESEARCH_MODEL_CASSETTE"].partition(":")[2],
                   seconds=round(time.monotonic() - began, 1), calls=len(recorder.calls) - first,
                   error=done.get("error_detail"), stop=recorder.stop)
    (args.output / f"summary-{number}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                                        encoding="utf-8")
    print("BASELINE " + json.dumps(summary, ensure_ascii=False), flush=True)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--seal", required=True)
    parser.add_argument("--project")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--first", type=int, default=1, help="number of the first trial (for resuming a batch)")
    parser.add_argument("--cap", type=int, default=150)
    args = parser.parse_args()
    args.source = args.source.resolve()
    args.output = args.output.resolve()
    if args.output.is_relative_to(args.source):
        parser.error("output must be outside the source directory")
    args.preset_cassette = "RESEARCH_MODEL_CASSETTE" in os.environ
    args.output.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(ROOT))
    recorder = Recorder(args.output / "calls.json", args.cap)
    subprocess.run = recorder
    failed = False
    for number in range(args.first, args.first + args.trials):
        summary = trial(number, args, recorder)
        failed = failed or summary["phase"] != "draft_review"
        if recorder.stop:
            break
    raise SystemExit(1 if failed or recorder.stop else 0)


if __name__ == "__main__":
    main()
