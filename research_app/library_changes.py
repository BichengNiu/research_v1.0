"""Lightweight committed library revision and transactional write guard."""
import hashlib
import json
import re
from uuid import uuid4

# Fixed business record contract, also used by the portable data format.
TABLES = {
    "sources": (("id",), ("id", "current_hash")),
    "source_versions": (("hash",), ("hash", "source_id", "path", "metadata")),
    "atom_versions": (("hash",), ("hash", "claim_id", "source_hash", "payload")),
    "atoms": (("claim_id",), ("claim_id", "version_hash")),
    "increments": (("target_hash",), ("target_hash", "payload")),
    "verification_events": (("id",), ("id", "seq", "payload")),
    "verification_targets": (("event_id", "version_hash"), ("event_id", "version_hash")),
    "atom_revisions": (("id",), ("id", "old_hash", "new_hash", "reason", "changed_at")),
    "projects": (("id",), ("id", "name", "objective")),
    "project_states": (("project_id",), ("project_id", "payload")),
    "project_files": (("project_id", "path"), ("project_id", "path", "hash")),
    "selection_runs": (("project_id", "run_id"), ("project_id", "run_id", "audit_hash", "review_key")),
    "selections": (("project_id", "run_id", "version_hash"), ("project_id", "run_id", "version_hash")),
}
SCHEMA_VERSION = 3
GENESIS = "0" * 64
EVENTS = ("INSERT", "UPDATE", "DELETE")


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def install(db):
    db.execute("""CREATE TABLE library_revision (
        id INTEGER PRIMARY KEY CHECK(id=1), seq INTEGER NOT NULL, hash TEXT NOT NULL,
        active INTEGER NOT NULL CHECK(active IN (0,1)), dirty INTEGER NOT NULL CHECK(dirty IN (0,1)))""")
    db.execute("INSERT INTO library_revision VALUES (1,0,?,0,0)", (GENESIS,))
    for table, (_, columns) in TABLES.items():
        for event in EVENTS:
            condition = ("WHEN " + " OR ".join(f"OLD.{column} IS NOT NEW.{column}" for column in columns)
                         if event == "UPDATE" else "")
            db.execute(f"""CREATE TRIGGER revision_{table}_{event.lower()} AFTER {event} ON {table} {condition}
                BEGIN
                  SELECT CASE WHEN (SELECT active FROM library_revision WHERE id=1) IS NOT 1
                    THEN RAISE(ABORT,'library write outside managed transaction') END;
                  UPDATE library_revision SET dirty=1 WHERE id=1 AND dirty=0;
                END""")


def head(db):
    return db.execute("SELECT seq,hash FROM library_revision WHERE id=1").fetchone()


def start(db):
    if not db.in_transaction or db.execute("SELECT active,dirty FROM library_revision WHERE id=1").fetchone() != (0,0):
        raise ValueError("managed library transaction required")
    db.execute("UPDATE library_revision SET active=1 WHERE id=1")


def finish(db):
    active, dirty = db.execute("SELECT active,dirty FROM library_revision WHERE id=1").fetchone()
    if not active:
        raise ValueError("managed library transaction required")
    if dirty:
        token = hashlib.sha256(uuid4().bytes).hexdigest()
        db.execute("UPDATE library_revision SET seq=seq+1,hash=? WHERE id=1", (token,))
    db.execute("UPDATE library_revision SET active=0,dirty=0 WHERE id=1")


def migrate_v2(db):
    """One atomic conversion: keep every business row and the previous committed head."""
    if not db.in_transaction:
        raise ValueError("library migration requires an explicit transaction")
    if (db.execute("SELECT mode FROM sync_control WHERE id=1").fetchone() != ("idle",)
            or db.execute("SELECT 1 FROM sync_pending LIMIT 1").fetchone()):
        raise ValueError("unfinished legacy library transaction")
    previous = db.execute("SELECT seq,hash FROM sync_batches ORDER BY seq DESC LIMIT 1").fetchone()
    seq, token = previous or (0, GENESIS)
    if type(seq) is not int or seq < 0 or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("invalid legacy library revision")
    for table in TABLES:
        for event in EVENTS:
            db.execute(f"DROP TRIGGER log_{table}_{event.lower()}")
    for table in ("sync_pending", "sync_batches", "sync_control"):
        db.execute(f"DROP TABLE {table}")
    install(db)
    db.execute("UPDATE library_revision SET seq=?,hash=? WHERE id=1", (seq, token))
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("library migration contains broken references")
