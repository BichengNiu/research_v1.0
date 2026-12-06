"""Transaction-level logical changes; no SQLite page or WAL replication."""
import hashlib
import json

# All columns are TEXT. Table/column identifiers are fixed, never supplied by a log.
TABLES = {
    "sources": (("id",), ("id", "current_hash")),
    "source_versions": (("hash",), ("hash", "source_id", "path", "metadata")),
    "chunks": (("source_hash", "chunk_id"), ("source_hash", "chunk_id", "payload")),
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
GENESIS = "0" * 64


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


def install(db):
    """Install durable triggers once; writes outside a managed transaction fail."""
    db.execute("CREATE TABLE IF NOT EXISTS sync_control (id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL CHECK(mode IN ('idle','record','replay')))")
    db.execute("INSERT INTO sync_control VALUES (1,'idle') ON CONFLICT(id) DO NOTHING")
    db.execute("CREATE TABLE IF NOT EXISTS sync_pending (seq INTEGER PRIMARY KEY, table_name TEXT NOT NULL, before_row TEXT, after_row TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS sync_batches (seq INTEGER PRIMARY KEY, hash TEXT NOT NULL UNIQUE, payload TEXT NOT NULL)")
    for table, (_, columns) in TABLES.items():
        def row(prefix):
            return "json_object(" + ",".join(f"'{c}',{prefix}.{c}" for c in columns) + ")"
        for event, before, after in (("INSERT", "NULL", row("NEW")),
                                     ("UPDATE", row("OLD"), row("NEW")),
                                     ("DELETE", row("OLD"), "NULL")):
            condition = f"WHEN {before} IS NOT {after}" if event == "UPDATE" else ""
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS log_{table}_{event.lower()}
                AFTER {event} ON {table} {condition}
                BEGIN
                  SELECT CASE WHEN (SELECT mode FROM sync_control WHERE id=1) NOT IN ('record','replay')
                    THEN RAISE(ABORT,'library write outside managed transaction') END;
                  INSERT INTO sync_pending(table_name,before_row,after_row)
                    SELECT '{table}', {before}, {after}
                    WHERE (SELECT mode FROM sync_control WHERE id=1)='record';
                END""")


def head(db):
    row = db.execute("SELECT seq,hash FROM sync_batches ORDER BY seq DESC LIMIT 1").fetchone()
    return tuple(row) if row else (0, GENESIS)


def hash_at(db, seq):
    if seq == 0:
        return GENESIS
    row = db.execute("SELECT hash FROM sync_batches WHERE seq=?", (seq,)).fetchone()
    return row[0] if row else None


def start(db, mode):
    if not db.in_transaction or mode not in ("record", "replay"):
        raise ValueError("managed transaction required")
    if db.execute("SELECT mode FROM sync_control WHERE id=1").fetchone() != ("idle",):
        raise ValueError("another library transaction is active")
    if db.execute("SELECT 1 FROM sync_pending LIMIT 1").fetchone():
        raise ValueError("unexpected pending changes")
    db.execute("UPDATE sync_control SET mode=? WHERE id=1", (mode,))


def finish(db):
    rows = [
        {"table": table, "before": json.loads(before) if before is not None else None,
         "after": json.loads(after) if after is not None else None}
        for table, before, after in db.execute(
            "SELECT table_name,before_row,after_row FROM sync_pending ORDER BY seq")
    ]
    if rows:
        seq, prev = head(db)
        body = {"schema": 1, "seq": seq + 1, "previous": prev, "changes": rows}
        batch = dict(body, hash=digest(body))
        db.execute("INSERT INTO sync_batches VALUES (?,?,?)",
                   (batch["seq"], batch["hash"], encode(batch)))
    db.execute("DELETE FROM sync_pending")
    db.execute("UPDATE sync_control SET mode='idle' WHERE id=1")


def batches_after(db, seq):
    if type(seq) is not int or seq < 0:
        raise ValueError("invalid sequence")
    for (payload,) in db.execute("SELECT payload FROM sync_batches WHERE seq>? ORDER BY seq", (seq,)):
        yield json.loads(payload)


def validate(batch):
    if not isinstance(batch, dict) or set(batch) != {"schema", "seq", "previous", "changes", "hash"}:
        raise ValueError("invalid batch fields")
    if type(batch["schema"]) is not int or batch["schema"] != 1 or type(batch["seq"]) is not int or batch["seq"] < 1:
        raise ValueError("invalid batch version")
    for field in ("previous", "hash"):
        v = batch[field]
        if not isinstance(v, str) or len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("invalid batch hash")
    if digest({k: v for k, v in batch.items() if k != "hash"}) != batch["hash"]:
        raise ValueError("batch checksum mismatch")
    rows = batch["changes"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("empty or invalid batch")
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"table", "before", "after"} or not isinstance(row["table"], str) or row["table"] not in TABLES:
            raise ValueError("invalid change")
        keys, columns = TABLES[row["table"]]
        before, after = row["before"], row["after"]
        for image in (before, after):
            if image is not None and (not isinstance(image, dict) or set(image) != set(columns)
                                      or any(v is not None and not isinstance(v, str) for v in image.values())
                                      or any(image[k] is None for k in keys)):
                raise ValueError("invalid row image")
        if before == after or (before is not None and after is not None and
                               any(before[k] != after[k] for k in keys)):
            raise ValueError("invalid row transition")


def apply(db, batch):
    """Replay a verified batch atomically; exact retries are no-ops."""
    validate(batch)
    db.execute("BEGIN IMMEDIATE")
    try:
        prior = hash_at(db, batch["seq"])
        if prior is not None:
            if prior != batch["hash"]:
                raise ValueError("conflicting batch at existing sequence")
            db.commit()
            return False
        seq, prev = head(db)
        if (batch["seq"], batch["previous"]) != (seq + 1, prev):
            raise ValueError("batch gap or divergent history")
        start(db, "replay")
        for row in batch["changes"]:
            table, before, after = row["table"], row["before"], row["after"]
            keys, columns = TABLES[table]
            image = before if before is not None else after
            where = " AND ".join(k + "=?" for k in keys)
            args = tuple(image[k] for k in keys)
            current = db.execute(f"SELECT {','.join(columns)} FROM {table} WHERE {where}", args).fetchone()
            expected = tuple(before[k] for k in columns) if before is not None else None
            if current != expected:
                raise ValueError("row conflict while restoring " + table)
            if after is None:
                db.execute(f"DELETE FROM {table} WHERE {where}", args)
            elif before is None:
                db.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                           tuple(after[k] for k in columns))
            else:
                db.execute(f"UPDATE {table} SET {','.join(k+'=?' for k in columns)} WHERE {where}",
                           tuple(after[k] for k in columns) + args)
        db.execute("INSERT INTO sync_batches VALUES (?,?,?)", (batch["seq"], batch["hash"], encode(batch)))
        db.execute("UPDATE sync_control SET mode='idle' WHERE id=1")
        db.commit()
        return True
    except BaseException:
        db.rollback()
        raise
