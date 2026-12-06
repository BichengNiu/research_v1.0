"""Shared-library management, versioned human corrections and verification."""
from datetime import datetime, timezone
import json
from uuid import uuid4

from research_app import library_changes, storage, workflow

information = workflow.information
validate = workflow.validate
common = workflow.common


def sources(db, *, include_inactive=False):
    sql = ("SELECT s.source_id,s.hash,s.path,s.metadata,d.current_hash FROM source_versions s "
           "JOIN sources d ON s.source_id=d.id")
    if not include_inactive:
        sql += " WHERE s.hash=d.current_hash"
    return [dict(source_id=sid, hash=digest, path=path, metadata=json.loads(metadata),
                 active=digest == current) for sid, digest, path, metadata, current in
            db.execute(sql + " ORDER BY s.path")]


def source_version(db, digest):
    row = db.execute("SELECT source_id,path,metadata FROM source_versions WHERE hash=?", (digest,)).fetchone()
    if not row:
        raise ValueError("unknown source version")
    return row[0], row[1], json.loads(row[2])


def require_reason(reason):
    if not common.nonempty(reason):
        raise ValueError("a researcher reason is required")


def update_book(db, digest, values, source_type, reason):
    require_reason(reason)
    if source_type not in workflow.SOURCE_TYPES or not isinstance(values, dict) or not set(values) <= set(workflow.host.FIELDS):
        raise ValueError("invalid bibliography fields")
    with storage.transaction(db):
        _, _, metadata = source_version(db, digest)
        fields = dict(metadata.get("bibliography", {}))
        for key, value in values.items():
            if not isinstance(value, str):
                raise ValueError("bibliography values must be text")
            value = value.strip()
            if not value:
                fields.pop(key, None)
            elif fields.get(key, {}).get("value") != value:
                fields[key] = dict(value=value, source="研究者录入", status="人工修订")
        if fields == metadata.get("bibliography", {}) and source_type == metadata.get("source_type"):
            return False
        metadata.update(bibliography=fields, source_type=source_type, bibliography_confirmed=True,
                        bibliography_revision={"reason": reason.strip(), "checked_at": datetime.now(timezone.utc).isoformat()})
        db.execute("UPDATE source_versions SET metadata=? WHERE hash=?", (storage.encode(metadata), digest))
    return True


def set_source_active(db, source_id, digest):
    """Deactivate by setting NULL; restore by choosing a retained version."""
    with storage.transaction(db):
        if not db.execute("SELECT 1 FROM sources WHERE id=?", (source_id,)).fetchone():
            raise ValueError("unknown source")
        if digest is not None and source_version(db, digest)[0] != source_id:
            raise ValueError("version belongs to another source")
        db.execute("UPDATE sources SET current_hash=? WHERE id=?", (digest, source_id))


def read_atom(db, version):
    row = db.execute("SELECT payload FROM atom_versions WHERE hash=?", (version,)).fetchone()
    if row is None:
        raise ValueError("unknown evidence version")
    return json.loads(row[0])


def active_atom(db, version):
    atom = read_atom(db, version)
    if db.execute("SELECT version_hash FROM atoms WHERE claim_id=?", (atom["claim_id"],)).fetchone() != (version,):
        raise ValueError("evidence has already been changed or withdrawn")
    return atom


def revision(db, previous, current, reason):
    db.execute("INSERT INTO atom_revisions VALUES (?,?,?,?,?)",
               (uuid4().hex, previous, current, reason.strip(), datetime.now(timezone.utc).isoformat()))


def validate_manual(db, digest, candidate, previous=None):
    sid, _, metadata = source_version(db, digest)
    # After intake, corrections may use accepted evidence, not discarded source text.
    # No new quotation, value, or original-source context can be asserted here.
    retained = {k: v for k, v in candidate.items() if k not in information.IDENTITY_FIELDS | {"id", "summary"}}
    if previous is not None:
        references = [previous]
    else:
        references = (json.loads(payload) for (payload,) in db.execute(
            "SELECT payload FROM atom_versions WHERE source_hash=?", (digest,)))
    if not any(retained == {k: v for k, v in reference.items()
                            if k not in information.IDENTITY_FIELDS | {"id", "summary"}}
               for reference in references):
        raise ValueError("原件已不保留；只能基于已验收引文修订摘要，新增证据须重新提供原件")
    if not common.nonempty(candidate.get("summary")):
        raise ValueError("信息摘要不能为空")
    bare = {k: v for k, v in candidate.items() if k not in information.IDENTITY_FIELDS}
    bare["id"] = validate.evidence_id(bare)
    links = {}
    if previous is not None and bare["id"] != previous["id"] and (
            information.semantic_content(bare, include_summary=False) ==
            information.semantic_content(previous, include_summary=False)):
        links[bare["id"]] = previous["id"]
    atom, = information.identify({"evidence": [bare]},
                                  {"evidence": [previous]} if previous else None, links)["evidence"]
    if atom["source_id"] != sid:
        raise ValueError("evidence belongs to another source")
    return atom


def pending_increment(db, version, atom):
    db.execute("INSERT INTO increments VALUES (?,?) ON CONFLICT(target_hash) DO NOTHING",
               (version, storage.encode({"evidence_hash": information.evidence_version(atom),
                "relation": "pending", "related_ids": [], "increment": "",
                "reason": "人工补录或修订，需重新评估增量关系", "compared": 0, "eligible": 0, "method": "human"})))


def add_atom(db, digest, candidate, reason):
    """Supplement a retained source with explicitly anchored evidence."""
    require_reason(reason)
    with storage.transaction(db):
        sid, _, _ = source_version(db, digest)
        if db.execute("SELECT current_hash FROM sources WHERE id=?", (sid,)).fetchone() != (digest,):
            raise ValueError("source version is not active")
        atom = validate_manual(db, digest, candidate)
        if db.execute("SELECT 1 FROM atom_versions WHERE claim_id=?", (atom["claim_id"],)).fetchone():
            raise ValueError("claim already exists; revise or restore it")
        version = storage.put_atom(db, digest, atom)
        revision(db, None, version, reason)
        pending_increment(db, version, atom)
        return version


def revise_atom(db, version, changes, reason):
    """Preserve the original and only allow source-anchored human corrections."""
    require_reason(reason)
    immutable = {"id", "source", "source_hash", "source_id", "claim_id", "origin_id", "chunk_id", "location", "status", "web_source"}
    if not isinstance(changes, dict) or immutable.intersection(changes):
        raise ValueError("cannot edit evidence identity or source location")
    with storage.transaction(db):
        old = active_atom(db, version)
        corrected = validate_manual(db, old["source_hash"], dict(old, **changes), old)
        new = storage.atom_version(old["source_hash"], corrected)
        if new == version:
            return version
        if corrected["claim_id"] != old["claim_id"] and db.execute(
                "SELECT 1 FROM atoms WHERE claim_id=?", (corrected["claim_id"],)).fetchone():
            raise ValueError("correction would overwrite another active claim")
        storage.put_atom(db, old["source_hash"], corrected)
        if corrected["claim_id"] != old["claim_id"]:
            db.execute("DELETE FROM atoms WHERE claim_id=?", (old["claim_id"],))
        revision(db, version, new, reason)
        # A human correction is not a new publication. Do not silently inherit
        # a possibly obsolete semantic increment decision.
        pending_increment(db, new, corrected)
        return new


def withdraw_atom(db, version, reason):
    require_reason(reason)
    with storage.transaction(db):
        atom = active_atom(db, version)
        db.execute("DELETE FROM atoms WHERE claim_id=?", (atom["claim_id"],))
        revision(db, version, None, reason)


def restore_atom(db, version, reason):
    require_reason(reason)
    with storage.transaction(db):
        atom = read_atom(db, version)
        if db.execute("SELECT 1 FROM atoms WHERE claim_id=?", (atom["claim_id"],)).fetchone():
            raise ValueError("claim already has an active version")
        latest = db.execute(
            "SELECT old_hash,new_hash FROM atom_revisions WHERE old_hash=? OR new_hash=? "
            "ORDER BY changed_at DESC,rowid DESC LIMIT 1", (version, version)).fetchone()
        if latest != (version, None):
            raise ValueError("only explicitly withdrawn evidence can be restored")
        db.execute("INSERT INTO atoms VALUES (?,?)", (atom["claim_id"], version))
        revision(db, None, version, reason)


def evidence_map(db, versions):
    if not isinstance(versions, (list, tuple)) or len(set(versions)) != len(versions):
        raise ValueError("duplicate evidence versions")
    atoms = {version: read_atom(db, version) for version in versions}
    by_id = {atom["id"]: atom for atom in atoms.values()}
    if len(by_id) != len(atoms):
        raise ValueError("multiple versions of one evidence identity")
    return atoms, by_id


def records_for(db, versions):
    rows = {}
    # Stay within SQLite's minimum variable limit for large selections.
    for start in range(0, len(versions), 500):
        batch = versions[start:start+500]
        for seq, payload in db.execute(
                "SELECT e.seq,e.payload FROM verification_events e JOIN verification_targets t "
                "ON e.id=t.event_id WHERE t.version_hash IN (" + ",".join("?" for _ in batch) + ")", batch):
            rows[seq] = json.loads(payload)
    return [rows[seq] for seq in sorted(rows)]


def verification_context(db, versions):
    _, atoms = evidence_map(db, versions)
    return information._context(records_for(db, versions), atoms)


def append_verification(db, event, targets):
    last = db.execute("SELECT id,seq FROM verification_events ORDER BY seq DESC LIMIT 1").fetchone()
    event = information.stamp_event(dict(event, library_version=library_changes.head(db)[1]), last[0] if last else None)
    seq = int(last[1]) + 1 if last else 1
    db.execute("INSERT INTO verification_events VALUES (?,?,?)", (event["id"], f"{seq:020d}", storage.encode(event)))
    db.executemany("INSERT INTO verification_targets VALUES (?,?)", [(event["id"], version) for version in targets])
    return event


def record_origin(db, versions, origin_reference, reason):
    with storage.transaction(db):
        _, atoms = evidence_map(db, versions)
        event = information.origin_event(atoms, records_for(db, versions), list(atoms), origin_reference, reason)
        return append_verification(db, event, versions)


def record_verification(db, version, status, supporting, contradicting, reason):
    versions = [version, *supporting, *contradicting]
    with storage.transaction(db):
        refs, atoms = evidence_map(db, versions)
        records = records_for(db, versions)
        target = refs[version]
        event = information.verification_event(atoms, records, target["id"], status,
                    [refs[k]["id"] for k in supporting], [refs[k]["id"] for k in contradicting], reason)
        if status != "unverified":
            # Copies of the same underlying text cannot corroborate each other.
            body = source_version(db, target["source_hash"])[2].get("body_hash")
            relevant = contradicting if status == "contradicted" else supporting
            for key in relevant:
                other = refs[key]
                other_body = source_version(db, other["source_hash"])[2].get("body_hash")
                if body and body == other_body:
                    raise ValueError("verification cannot use copied source text")
        return append_verification(db, event, [version])
