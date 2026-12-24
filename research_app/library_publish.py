"""Background confirmation of an intake batch: persistent progress and one job per source snapshot.

The write lock held by publish_batch still guards the only commit. This module records what the
job is doing, recognizes repeated requests, and reports the database outcome after a refresh.
"""
if __name__ == "__main__":
    raise SystemExit("未知命令: python -m research_app.library_publish")


from threading import Lock
from time import time
import sqlite3

from filelock import Timeout

from research_app import jobs as jobs_mod
from research_app import library_ingest
from research_app import projects as projects_mod
from research_core import common

RECORD = "publish-job.json"
WRITE_INTERVAL = 1.0
_start = Lock()


def selection(state, sources):
    """Sources this confirmation covers, as (path, hash) pairs: the batch and snapshot identity."""
    chosen = None if sources is None else set(sources)
    return sorted((row["source"], row["hash"]) for row in state["sources"]
                  if chosen is None or row["source"] in chosen)


def identity(folder, state, sources):
    return common.key([folder.name, selection(state, sources)])


def read(folder):
    path = folder / RECORD
    return common.read_json(path) if path.is_file() else None


def _save(folder, record):
    projects_mod.save(folder / RECORD, record)


class Recorder:
    """Persist job progress, writing at most once per interval except on stage changes."""

    def __init__(self, folder, record):
        self.folder, self.record, self.last = folder, record, 0.0

    def update(self, force=False, **changes):
        self.record.update(changes, updated=time())
        now = time()
        if force or now - self.last >= WRITE_INTERVAL:
            self.last = now
            _save(self.folder, self.record)

    def progress(self, stage, done, total, requests):
        # A model request takes seconds, so each new request is worth a write.
        force = stage != self.record["stage"] or requests != self.record["requests"]
        self.update(force=force, stage=stage, done=done, total=total, requests=requests)


def execute(root, folder, state, key, sources, *, progress=None):
    """Run publish_batch with persisted progress; the worker passes its JobProgress."""
    record = read(folder)
    recorder = Recorder(folder, record)
    try:
        generate = jobs_mod.job_generator(state, key, compact=False, progress=progress)
        library_ingest.publish_batch(root, folder, generate, sources=sources, progress=recorder.progress)
    except Timeout:
        # Another writer holds the lock: the batch is being imported, which is not a failure.
        recorder.update(force=True, status="busy", stage="busy")
    except (ValueError, OSError, sqlite3.Error) as exc:
        text = str(exc)
        recorder.update(force=True, status="failed", error=text.replace(key, "[密钥已隐藏]") if key else text)
    except BaseException as exc:
        recorder.update(force=True, status="failed", error=jobs_mod.error_chain(exc).replace(key or "\0", "[密钥已隐藏]"))
        raise
    else:
        recorder.update(force=True, status="done", stage="done")


def start(root, folder, state, key, sources, worker, retain=None, closing=False):
    """Queue the batch import unless this batch already has a job; repeated clicks follow that job."""
    with _start:
        if worker.progress(folder) is not None:
            return False
        existing = read(folder)
        now = time()
        resumed = existing is not None and existing["identity"] == identity(folder, state, sources) \
            and existing["status"] in {"running", "busy"}
        record = dict(identity=identity(folder, state, sources),
                      sources=None if sources is None else list(sources), status="running",
                      closing=closing, stage="assess", done=0, total=0, requests=0, error=None,
                      started=existing["started"] if resumed else now, updated=now)
        _save(folder, record)
        work = lambda progress=None: execute(root, folder, state, key, sources, progress=progress)
        worker.submit(folder, retain(work) if retain else work)
        return True


STAGE_TEXT = {"commit": "正在提交到资料库。", "busy": "等待其他写入完成。"}


def stage_text(record):
    return STAGE_TEXT.get(record["stage"] if record else None, "正在对照已有资料并判断关系。")


def can_resume(state, key):
    """Resuming needs model credentials: a DeepSeek key, or the local subscription login checked by the job."""
    return state["provider"] != "deepseek" or bool(key)


def needs_closing(state, sources, job):
    """All sources are saved but the batch is still open: close it once, never again after a failure."""
    return sources is None and job["kind"] == "done" and state["phase"] != "library_committed"


def status(root, folder, state, sources, active):
    """Reconcile the job record with the database receipt.

    kind: idle | running | done | close_failed | partial | failed. The database wins over the record, so a
    refresh after the commit never reports failure for resources that were saved."""
    wanted = {source for source, _ in selection(state, sources)}
    committed = library_ingest.committed_sources(root, state) & wanted
    record = read(folder)
    mine = record is not None and record["identity"] == identity(folder, state, sources)
    if active:
        return dict(kind="running", record=record, committed=committed, own=mine, interrupted=False)
    if mine and record["status"] in {"running", "busy"}:
        # No executing job: the process ended or restarted, or a competing writer held the lock.
        return dict(kind="running", record=record, committed=committed, own=True, interrupted=True)
    if wanted and committed == wanted:
        # Everything is saved; only an attempt to close the batch can still have failed.
        failed = mine and record["status"] == "failed" and record.get("closing")
        return dict(kind="close_failed" if failed else "done", record=record if mine else None,
                    committed=committed, own=mine, interrupted=False)
    if mine and record["status"] == "failed":
        return dict(kind="partial" if committed else "failed", record=record, committed=committed, own=True,
                    interrupted=False)
    return dict(kind="partial" if committed else "idle", record=None, committed=committed, own=False,
                interrupted=False)
