"""Offline synthesis replay against a project and its saved AI configuration."""
import argparse
from contextlib import closing, nullcontext
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research_app import library_projects
from research_app import jobs as jobs_mod
from research_app import chatgpt
from research_core import common
from research_app import host
from research_app.stages.synthesis import pipeline as pipeline_mod
from research_app.stages.synthesis import repair as repair_mod
from research_app import calls as calls_mod, projects as projects_mod


def diagnostic_repairs(replayed):
    """Replay failed semantic repairs by request summary, never as strict cache hits."""
    original = repair_mod.targeted_repair

    def repair(generate, checkpoint, *args, **kwargs):
        if not checkpoint.name.startswith("semantic-repair-") or (checkpoint / "repairs").exists():
            return original(generate, checkpoint, *args, **kwargs)
        rows = [common.load_record(path) for path in (checkpoint / "rejected-repairs").glob("*.json")]

        def recorded(prompt, data):
            summary = dict(failing_blocks=[block["index"] for block in data["failing_blocks"]],
                           missing_count=len(data["missing_important_evidence"]),
                           suggested_count=len(data["suggested_evidence"]),
                           feedback_hash=common.key(data["validation_feedback"]))
            matches = [row for row in rows if row["stage"] == "repair" and row.get("request") == summary]
            if len(matches) != 1:
                raise AssertionError(f"{checkpoint.name}: expected one rejected response for {summary}")
            replayed.append(checkpoint.name)
            return matches[0]["response"]

        offline = calls_mod.bounded(recorded, identity=generate.execution_identity)
        return original(offline, checkpoint, *args, **kwargs)

    return patch.object(repair_mod, "targeted_repair", repair)


def replay(project, run, *, diagnose=False):
    project = project.resolve()
    if (project / "state.json").exists():
        state = projects_mod.read(project / "state.json")
    else:
        database = project.parents[1] / "research.db"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            state = library_projects.read_state(db, project.name)
    state.update(synth_run=run, history=[], phase="synthesis_queued")
    calls, replayed = [], []

    def reject(prompt, payload, **kwargs):
        step = jobs_mod.model_step(state["phase"], prompt, payload)
        calls.append(f"{step} ({prompt[:90]})")
        raise AssertionError(f"Checkpoint miss: {calls[-1]}")

    with TemporaryDirectory() as temp:
        folder = shutil.copytree(project, Path(temp) / "project")
        _, work = common.run_paths(folder, run, "synthesize")
        expected = {name: (work / name).read_bytes() for name in ("candidate.json", "candidate.md")}
        for path in work.glob("candidate.*"):
            path.unlink()
        # save_sections overwrites pre-review results with reviewed text. Later
        # parts of a split section and reviews need the original statements.
        # Rebuild from raw draft checkpoints and also check every section key.
        large = folder / "checkpoints" / run / "large"
        for name in ("sealed.json", "mapping.json"):  # replay the steps, not the committed result
            (large / name).unlink(missing_ok=True)
        sections = {path: common.load_record(path)["identity"]
                    for path in large.glob("section-*.json")} if diagnose else {}
        for path in sections:
            path.unlink()
        with (patch.object(chatgpt, "local_mode", return_value=True),
              patch.object(chatgpt, "check_login", return_value=None),
              patch.object(chatgpt, "generate", reject), patch.object(host, "model", reject)):
            identity = jobs_mod.job_generator(state, "offline").execution_identity
        generate = calls_mod.bounded(reject, identity=identity)
        with diagnostic_repairs(replayed) if diagnose else nullcontext():
            try:
                pipeline_mod.synthesis_job(folder, state, generate)
            finally:
                if calls:
                    raise AssertionError(f"{len(calls)} checkpoint misses: {calls}")
        for path, identity in sections.items():
            if common.load_record(path)["identity"] != identity:
                raise AssertionError(f"{path.name} identity changed")
        for name, original in expected.items():
            if (work / name).read_bytes() != original:
                raise AssertionError(f"{name} differs from original")
    mode = f"diagnostic, {len(replayed)} rejected responses replayed {replayed}" if diagnose else "strict"
    print(f"{run}: {mode}, 0 model calls, candidate.json and candidate.md byte-identical")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("run")
    parser.add_argument("--diagnose", action="store_true",
                        help="rebuild overwritten sections and replay rejected semantic repairs (not strict G1)")
    args = parser.parse_args()
    replay(args.project, args.run, diagnose=args.diagnose)
