"""Versioned shared-library storage, independent of research projects.

The caller supplies accepted source and evidence records from Retrieve. No AI
calls, credential storage, or legacy project migration belong in this module.
"""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import sqlite3

from research_app import library_changes, search

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    current_hash TEXT,
    FOREIGN KEY (id, current_hash) REFERENCES source_versions(source_id, hash)
);
CREATE TABLE IF NOT EXISTS source_versions (
    hash TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id),
    path TEXT NOT NULL UNIQUE,
    metadata TEXT NOT NULL,
    UNIQUE (source_id, hash)
);
CREATE TABLE IF NOT EXISTS chunks (
    source_hash TEXT NOT NULL REFERENCES source_versions(hash),
    chunk_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (source_hash, chunk_id)
);
CREATE TABLE IF NOT EXISTS atom_versions (
    hash TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL,
    source_hash TEXT NOT NULL REFERENCES source_versions(hash),
    payload TEXT NOT NULL,
    UNIQUE (claim_id, hash)
);
CREATE TABLE IF NOT EXISTS atoms (
    claim_id TEXT PRIMARY KEY,
    version_hash TEXT NOT NULL,
    FOREIGN KEY (claim_id, version_hash) REFERENCES atom_versions(claim_id, hash)
);
CREATE TABLE IF NOT EXISTS increments (
    target_hash TEXT PRIMARY KEY REFERENCES atom_versions(hash),
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS atom_summary ON atom_versions(json_extract(payload,'$.summary'));
CREATE TABLE IF NOT EXISTS verification_events (
    id TEXT PRIMARY KEY,
    seq TEXT NOT NULL UNIQUE,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS verification_targets (
    event_id TEXT NOT NULL REFERENCES verification_events(id),
    version_hash TEXT NOT NULL REFERENCES atom_versions(hash),
    PRIMARY KEY(event_id,version_hash)
);
CREATE INDEX IF NOT EXISTS verification_by_version ON verification_targets(version_hash);
CREATE TABLE IF NOT EXISTS atom_revisions (
    id TEXT PRIMARY KEY,
    old_hash TEXT REFERENCES atom_versions(hash),
    new_hash TEXT REFERENCES atom_versions(hash),
    reason TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    objective TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS selections (
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL,
    version_hash TEXT NOT NULL REFERENCES atom_versions(hash),
    PRIMARY KEY (project_id, run_id, version_hash)
);
CREATE TABLE IF NOT EXISTS selection_runs (
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL,
    audit_hash TEXT NOT NULL,
    review_key TEXT NOT NULL,
    PRIMARY KEY(project_id, run_id)
);
CREATE TABLE IF NOT EXISTS project_states (
    project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_files (
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    hash TEXT NOT NULL,
    PRIMARY KEY(project_id, path)
);
CREATE INDEX IF NOT EXISTS selection_review_key ON selection_runs(project_id,review_key);
CREATE INDEX IF NOT EXISTS atoms_by_source ON atom_versions(source_hash);
CREATE INDEX IF NOT EXISTS selections_by_version ON selections(version_hash);
"""


encode = library_changes.encode


def open_library(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        search.register_library_functions(db)
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 10000")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            # Only a brand-new database needs DDL or a writer lock.
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                existing = db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchone()
                if existing:
                    raise ValueError("refusing to initialize an unrelated database")
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                library_changes.install(db)
                search.install_library_index(db)
                db.execute("PRAGMA user_version = 1")
                version = 1
            db.commit()
        if version != 1:
            raise ValueError("unsupported library schema version")
        return db
    except BaseException:
        db.close()
        raise


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        library_changes.start(db, "record")
        yield
        library_changes.finish(db)
        db.commit()
    except BaseException:
        db.rollback()
        raise


def require_transaction(db):
    if not db.in_transaction:
        raise ValueError("library writes require an explicit transaction")


def add_source(db, source_id, source_hash, path, metadata, chunks):
    """Insert an immutable source version; duplicate bytes do not create a new source."""
    require_transaction(db)
    existing = db.execute(
        "SELECT source_id FROM source_versions WHERE hash=?", (source_hash,)
    ).fetchone()
    if existing:
        return existing[0], False
    db.execute("INSERT INTO sources(id) VALUES (?) ON CONFLICT(id) DO NOTHING", (source_id,))
    db.execute("INSERT INTO source_versions VALUES (?,?,?,?)",
               (source_hash, source_id, str(path), encode(metadata)))
    db.executemany("INSERT INTO chunks VALUES (?,?,?)",
                   [(source_hash, chunk["chunk_id"], encode(chunk)) for chunk in chunks])
    db.execute("UPDATE sources SET current_hash=? WHERE id=?", (source_hash, source_id))
    return source_id, True


def atom_version(source_hash, atom):
    return hashlib.sha256(encode([source_hash, atom]).encode("utf-8")).hexdigest()


def put_atom(db, source_hash, atom):
    """Publish an accepted atom version without replacing its historical record."""
    require_transaction(db)
    source = db.execute(
        "SELECT source_id FROM source_versions WHERE hash=?", (source_hash,)
    ).fetchone()
    if source is None or source[0] != atom["source_id"]:
        raise ValueError("atom source does not match accepted source version")
    payload = encode(atom)
    version = atom_version(source_hash, atom)
    claim = atom["claim_id"]
    db.execute("INSERT INTO atom_versions VALUES (?,?,?,?) ON CONFLICT(hash) DO NOTHING",
               (version, claim, source_hash, payload))
    existing = db.execute("SELECT source_hash, payload FROM atom_versions WHERE hash=?",
                          (version,)).fetchone()
    if existing != (source_hash, payload):
        raise ValueError("atom version collision")
    db.execute("INSERT INTO atoms VALUES (?,?) ON CONFLICT(claim_id) "
               "DO UPDATE SET version_hash=excluded.version_hash", (claim, version))
    return version


def current_atoms(db):
    return [atom for _, atom in search.query_library(db)]


def freeze_selection(db, project_id, run_id, versions):
    """Publish a frozen selection once; never silently change a run's evidence."""
    require_transaction(db)
    if not versions or len(set(versions)) != len(versions):
        raise ValueError("selection must contain distinct evidence versions")
    if db.execute("SELECT 1 FROM selections WHERE project_id=? AND run_id=?",
                  (project_id, run_id)).fetchone():
        raise ValueError("selection run already exists")
    db.executemany("INSERT INTO selections VALUES (?,?,?)",
                   [(project_id, run_id, version) for version in versions])


def selected_atoms(db, project_id, run_id):
    rows = db.execute(
        "SELECT v.payload FROM selections s JOIN atom_versions v ON s.version_hash=v.hash "
        "WHERE s.project_id=? AND s.run_id=? ORDER BY v.claim_id", (project_id, run_id)
    )
    return [json.loads(row[0]) for row in rows]


def backup_library(db, target):
    """Produce a consistent standalone SQLite snapshot, not a copy of a live WAL file."""
    if db.in_transaction:
        raise ValueError("cannot back up an uncommitted library transaction")
    target = Path(target)
    if target.exists():
        raise FileExistsError(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    copy = sqlite3.connect(target)
    try:
        db.backup(copy)
        if copy.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("database backup failed integrity check")
        if copy.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("database backup contains broken references")
    except BaseException:
        copy.close()
        target.unlink(missing_ok=True)
        raise
    else:
        copy.close()
    return target
