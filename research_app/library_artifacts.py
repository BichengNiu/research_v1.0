"""Content-addressed project results with reference-safe object retirement."""
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
import logging
import re
import sqlite3

from research_app import storage
from research_core import common



def relative_path(value):
    path = PurePosixPath(value)
    if (not isinstance(value,str) or "\\" in value or path.as_posix() != value
            or len(path.parts) < 2 or path.parts[0] not in {"output","checkpoints"}
            or any(p in {"..",".",".git"} for p in path.parts)):
        raise ValueError("unsafe project artifact path")
    return value


def object_path(digest):
    if not isinstance(digest,str) or not re.fullmatch(r"sha256:[0-9a-f]{64}",digest):
        raise ValueError("invalid artifact hash")
    return "artifacts/" + digest[7:]


@contextmanager
def transaction(db, root):
    """Retire only touched objects after commit or rollback, never live references."""
    touched = set()
    try:
        with storage.transaction(db):
            yield touched
    finally:
        if touched:
            try:
                db.execute("BEGIN IMMEDIATE")
                try:
                    referenced = {row[0] for row in db.execute(
                        "SELECT DISTINCT hash FROM project_files WHERE hash IN (SELECT value FROM json_each(?))",
                        (storage.encode(sorted(touched)),))}
                    for digest in touched - referenced:
                        common.safe_path(Path(root) / object_path(digest)).unlink(missing_ok=True)
                finally:
                    db.rollback()
            except (OSError, sqlite3.Error, ValueError) as exc:
                # The business transaction is already finished; a locked file
                # must not turn a successful research commit into a false failure.
                logging.getLogger(__name__).warning("Artifact cleanup deferred: %s", type(exc).__name__)


def capture_run(db, root, project_id, folder, run, touched):
    """Capture this run only, including draft and resumable checkpoints."""
    storage.require_transaction(db)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",run):
        raise ValueError("invalid artifact run")
    scopes = ["output/"+run, "checkpoints/"+run]
    scopes += ["output/."+kind+"-"+run for kind in ("retrieve","synthesize","analyze")]
    for scope in scopes:
        base = common.safe_path(folder/scope)
        prefix = scope+"/"
        old = dict(db.execute("SELECT path,hash FROM project_files WHERE project_id=? AND substr(path,1,?)=?",
                              (project_id,len(prefix),prefix)))
        current = set()
        if base.exists():
            if not base.is_dir():
                raise ValueError("invalid project run directory")
            for path in sorted(base.rglob("*")):
                common.safe_path(path)
                if path.is_dir():
                    continue
                relative = relative_path(path.relative_to(folder).as_posix())
                digest, _ = common.file_digest(path)
                current.add(relative)
                obj = common.safe_path(Path(root)/object_path(digest))
                if old.get(relative) == digest and obj.is_file():
                    continue
                if obj.exists():
                    if common.file_digest(obj)[0] != digest:
                        raise ValueError("artifact object corruption")
                else:
                    raw = common.read_bytes(path)
                    if common.digest(raw) != digest:
                        raise ValueError("artifact changed during capture")
                    common.atomic(obj,raw)
                    touched.add(digest)
                if relative in old and old[relative] != digest:
                    touched.add(old[relative])
                db.execute("INSERT INTO project_files VALUES (?,?,?) ON CONFLICT(project_id,path) "
                           "DO UPDATE SET hash=excluded.hash",(project_id,relative,digest))
        for removed in old.keys()-current:
            touched.add(old[removed])
            db.execute("DELETE FROM project_files WHERE project_id=? AND path=?",(project_id,removed))


def materialize(db, root, project_id, folder, *, run=None):
    """Restore committed artifacts to a disposable working directory."""
    rows = db.execute("SELECT path,hash FROM project_files WHERE project_id=? ORDER BY path",(project_id,))
    for relative,digest in rows:
        relative_path(relative)
        if run is not None and relative.split("/")[1] not in {
                run, ".retrieve-"+run, ".synthesize-"+run, ".analyze-"+run}:
            continue
        target = common.safe_path(folder/relative)
        if target.exists() and common.file_digest(target)[0] == digest:
            continue
        obj = common.safe_path(Path(root)/object_path(digest))
        raw = common.read_bytes(obj)
        if common.digest(raw) != digest:
            raise ValueError("artifact object corruption")
        common.atomic(target,raw)
